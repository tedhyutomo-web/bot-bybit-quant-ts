import os
import time
import math
import json
import bisect
import urllib.parse
import urllib.request

# ==============================================================================
# KONFIGURASI BACKTEST: SOLUSI 2 (15M + FILTER 4H) vs SOLUSI 3 (1H SWING)
# ==============================================================================
BYBIT_BASE = os.getenv("BYBIT_API_BASE", "https://api.bybit.com").rstrip("/")
RELAY_SECRET = os.getenv("RELAY_SECRET", "").strip()
DAYS = int(os.getenv("BACKTEST_DAYS", "180"))
COINS = [
    "BTCUSDT", "ETHUSDT", "SOLUSDT", "XRPUSDT", "NEARUSDT",
    "ADAUSDT", "AVAXUSDT", "LINKUSDT", "SUIUSDT", "BNBUSDT",
]

FEE_SLIPPAGE_PCT = 0.0010   # 0.10% pulang-pergi (konservatif)
MISSED_TRAIN_PCT = 0.012    # 1.20% batal antre

SCENARIOS = [
    ("S2A_15M_ADX4H",  "Solusi 2A: M1 15m + ADX4H>=20 (TP 1.35R)",          1.35),
    ("S2B_15M_FULL4H", "Solusi 2B: M1 15m + ADX4H>=20 & CHOP4H<=55 (1.35R)", 1.35),
    ("S3A_1H_135",     "Solusi 3A: M1 1H Swing (TP 1.35R, No BE+)",          1.35),
    ("S3B_1H_150",     "Solusi 3B: M1 1H Swing (TP 1.50R, No BE+)",          1.50),
]

# ==============================================================================
# FETCH DATA HISTORIS BYBIT V5 (PAGINATION)
# ==============================================================================
def _headers():
    h = {"Accept": "application/json", "User-Agent": "ApexBacktest/2.0"}
    if RELAY_SECRET:
        h["x-relay-secret"] = RELAY_SECRET
    return h

def fetch_klines_range(symbol, interval_min, start_ms, end_ms):
    all_rows = {}
    cur_end = end_ms
    step_ms = interval_min * 60 * 1000
    for _ in range(35):
        qs = urllib.parse.urlencode({
            "category": "linear", "symbol": symbol,
            "interval": str(interval_min), "limit": 1000, "end": cur_end
        })
        url = f"{BYBIT_BASE}/v5/market/kline?{qs}"
        req = urllib.request.Request(url, headers=_headers(), method="GET")
        try:
            with urllib.request.urlopen(req, timeout=15) as resp:
                data = json.loads(resp.read().decode())
                raw = data.get("result", {}).get("list", []) if data.get("retCode") == 0 else []
        except Exception as e:
            print(f"⚠️ Gagal fetch {symbol} {interval_min}m: {e}")
            break
        if not raw:
            break
        oldest_ts = None
        for r in raw:
            ts = int(r[0])
            all_rows[ts] = (ts, float(r[1]), float(r[2]), float(r[3]), float(r[4]), float(r[5]))
            if oldest_ts is None or ts < oldest_ts:
                oldest_ts = ts
        if oldest_ts is None or oldest_ts <= start_ms:
            break
        cur_end = oldest_ts - step_ms
        time.sleep(0.08)

    sorted_rows = [all_rows[k] for k in sorted(all_rows.keys())]
    if len(sorted_rows) < 60:
        return None
    return {
        "t": [x[0] for x in sorted_rows],
        "o": [x[1] for x in sorted_rows],
        "h": [x[2] for x in sorted_rows],
        "l": [x[3] for x in sorted_rows],
        "c": [x[4] for x in sorted_rows],
        "v": [x[5] for x in sorted_rows],
    }

# ==============================================================================
# INDIKATOR PRECOMPUTED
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
    ag = wilder_rma(gains[1:], period)
    al = wilder_rma(losses[1:], period)
    for i in range(len(ag)):
        if ag[i] is None or al[i] is None:
            continue
        out[i + 1] = (100.0 if ag[i] > 0 else 50.0) if al[i] <= 1e-12 else 100.0 - (100.0 / (1.0 + ag[i] / al[i]))
    return out

def adx_di_series(h, l, c, period=14):
    n = len(c)
    adx_o, pdi_o, mdi_o = [0.0] * n, [0.0] * n, [0.0] * n
    if n < period * 2 + 2:
        return adx_o, pdi_o, mdi_o
    tr_s, pdm_s, mdm_s = [], [], []
    for i in range(1, n):
        up = h[i] - h[i - 1]
        dn = l[i - 1] - l[i]
        pdm_s.append(up if (up > dn and up > 0) else 0.0)
        mdm_s.append(dn if (dn > up and dn > 0) else 0.0)
        tr_s.append(max(h[i] - l[i], abs(h[i] - c[i - 1]), abs(l[i] - c[i - 1])))
    sm_tr = wilder_rma(tr_s, period)
    sm_p = wilder_rma(pdm_s, period)
    sm_m = wilder_rma(mdm_s, period)
    dx_vals, dx_idx = [], []
    for i, (tv, pv, mv) in enumerate(zip(sm_tr, sm_p, sm_m)):
        if tv is None or tv <= 1e-12:
            continue
        pdi = 100.0 * pv / tv
        mdi = 100.0 * mv / tv
        den = pdi + mdi
        dx_vals.append(100.0 * abs(pdi - mdi) / den if den > 1e-12 else 0.0)
        dx_idx.append(i + 1)
        pdi_o[i + 1], mdi_o[i + 1] = pdi, mdi
    adx_s = wilder_rma(dx_vals, period)
    for idx, val in zip(dx_idx, adx_s):
        if val is not None:
            adx_o[idx] = val
    return adx_o, pdi_o, mdi_o

def chop_at(h, l, c, idx, period=14):
    if idx < period:
        return 50.0
    tr_sum = sum(max(h[i] - l[i], abs(h[i] - c[i - 1]), abs(l[i] - c[i - 1])) for i in range(idx - period + 1, idx + 1))
    rng = max(h[idx - period + 1:idx + 1]) - min(l[idx - period + 1:idx + 1])
    if rng <= 1e-12 or tr_sum <= 0:
        return 100.0
    return 100.0 * math.log10(tr_sum / rng) / math.log10(period)

def er_at(c, idx, period=10):
    if idx < period:
        return 0.0
    vol = sum(abs(c[i] - c[i - 1]) for i in range(idx - period + 1, idx + 1))
    return abs(c[idx] - c[idx - period]) / vol if vol > 1e-12 else 0.0

# ==============================================================================
# SIMULASI TRADE MURNI (TANPA BE+, PESIMISTIS: CEK SL DULU)
# ==============================================================================
def simulate_trade(kl, start_i, direction, entry_px, sl_px, tp_px, tp_mult, timeout_bars=2):
    is_long = direction == "LONG"
    filled_i = None
    for j in range(start_i + 1, min(len(kl["c"]), start_i + 1 + timeout_bars)):
        hi, lo, cl = kl["h"][j], kl["l"][j], kl["c"][j]
        if (is_long and lo <= entry_px) or ((not is_long) and hi >= entry_px):
            filled_i = j
            break
        away = ((cl - entry_px) / entry_px) if is_long else ((entry_px - cl) / entry_px)
        if away >= MISSED_TRAIN_PCT:
            return None, start_i + 1
    if filled_i is None:
        return None, start_i + timeout_bars

    init_risk = abs(entry_px - sl_px)
    fee_r = (FEE_SLIPPAGE_PCT * entry_px) / init_risk

    for j in range(filled_i + 1, len(kl["c"])):
        hi, lo = kl["h"][j], kl["l"][j]
        hit_sl = (lo <= sl_px) if is_long else (hi >= sl_px)
        hit_tp = (hi >= tp_px) if is_long else (lo <= tp_px)
        if hit_sl:
            return {"status": "SL", "r": -1.0 - fee_r}, j
        if hit_tp:
            return {"status": "TP", "r": tp_mult - fee_r}, j

    return None, len(kl["c"]) - 1

# ==============================================================================
# SOLUSI 2: M1 15M + MACRO REGIME FILTER 4H
# ==============================================================================
def backtest_15m_macro4h(k4h, k1h, k15, btc_15, tp_mult, check_chop4h=False):
    c4, c1 = k4h["c"], k1h["c"]
    o15, h15, l15, c15, v15 = k15["o"], k15["h"], k15["l"], k15["c"], k15["v"]

    ema20_4h = ema_series(c4, 20)
    adx_4h, _, _ = adx_di_series(k4h["h"], k4h["l"], c4, 14)

    ema50_1h = ema_series(c1, 50)
    adx_1h, pdi_1h, mdi_1h = adx_di_series(k1h["h"], k1h["l"], c1, 14)

    ema7_15 = ema_series(c15, 7)
    ema14_15 = ema_series(c15, 14)
    ema20_15 = ema_series(c15, 20)
    ema28_15 = ema_series(c15, 28)
    atr_15 = atr_series(h15, l15, c15, 14)
    rsi_15 = rsi_series(c15, 14)
    adx_15, _, _ = adx_di_series(h15, l15, c15, 14)

    b_ema7_15 = ema_series(btc_15["c"], 7)
    b_ema14_15 = ema_series(btc_15["c"], 14)
    b_adx_15, _, _ = adx_di_series(btc_15["h"], btc_15["l"], btc_15["c"], 14)

    trades = []
    i = 60
    cooldown_until_ms = 0

    while i < len(c15) - 3:
        ts_now = k15["t"][i]
        if ts_now < cooldown_until_ms:
            i += 1
            continue

        i4 = bisect.bisect_right(k4h["t"], ts_now) - 1
        i1 = bisect.bisect_right(k1h["t"], ts_now) - 1
        ib15 = bisect.bisect_right(btc_15["t"], ts_now) - 1
        if i4 < 30 or i1 < 55 or ib15 < 30:
            i += 1
            continue
        if any(x is None for x in (ema20_4h[i4], ema50_1h[i1], ema7_15[i], ema14_15[i], ema20_15[i], ema28_15[i], atr_15[i])):
            i += 1
            continue

        # --- FILTER MAKRO 4H (SOLUSI 2) ---
        if adx_4h[i4] < 20.0:
            i += 1
            continue
        if check_chop4h and chop_at(k4h["h"], k4h["l"], c4, i4, 14) > 55.0:
            i += 1
            continue

        price = c15[i]
        atr = atr_15[i] or (price * 0.005)
        if adx_1h[i1] < 18 or chop_at(k1h["h"], k1h["l"], c1, i1, 14) > 55 or er_at(c1, i1, 10) < 0.25:
            i += 1
            continue

        if price > ema20_4h[i4] and price > ema50_1h[i1] and pdi_1h[i1] > mdi_1h[i1]:
            d = "LONG"
        elif price < ema20_4h[i4] and price < ema50_1h[i1] and mdi_1h[i1] > pdi_1h[i1]:
            d = "SHORT"
        else:
            i += 1
            continue

        b_bull = btc_15["c"][ib15] > b_ema14_15[ib15] and b_ema7_15[ib15] >= b_ema14_15[ib15]
        b_bear = btc_15["c"][ib15] < b_ema14_15[ib15] and b_ema7_15[ib15] <= b_ema14_15[ib15]
        b_side = (b_adx_15[ib15] < 20.0) or (chop_at(btc_15["h"], btc_15["l"], btc_15["c"], ib15, 14) > 55.0) or (not b_bull and not b_bear)
        searah_btc = (not b_side) and (b_bull if d == "LONG" else b_bear)

        dist_ema = min(abs(price - ema14_15[i]), abs(price - ema20_15[i]))
        rng = max(h15[i] - l15[i], price * 0.0001)
        strong = (
            (l15[i] >= l15[i - 1] * 0.999 and c15[i] > o15[i] and (c15[i] - l15[i]) / rng >= 0.60)
            if d == "LONG" else
            (h15[i] <= h15[i - 1] * 1.001 and c15[i] < o15[i] and (h15[i] - c15[i]) / rng >= 0.60)
        )
        reclaim = (c15[i] >= ema7_15[i]) if d == "LONG" else (c15[i] <= ema7_15[i])

        if not (dist_ema <= atr * 0.85 and strong and reclaim and searah_btc):
            i += 1
            continue

        score = (20 if adx_15[i] >= 25 else (14 if adx_15[i] >= 20 else 8))
        rsi = rsi_15[i]
        score += (15 if (45 <= rsi <= 68 if d == "LONG" else 32 <= rsi <= 55) else 8)
        score += (10 if dist_ema <= atr * 0.45 else 5)
        score += 18
        avg_v = sum(v15[i - 20:i]) / 20.0
        rel_v = v15[i] / max(1e-9, avg_v)
        score += (12 if rel_v >= 1.0 else (8 if rel_v >= 0.6 else 4)) + 10
        if score < 75:
            i += 1
            continue

        entry_px = min(price, ema7_15[i]) if d == "LONG" else max(price, ema7_15[i])
        sl_pct = max(0.005, min(0.018, (atr * 1.3) / entry_px))
        sl_px = entry_px * (1.0 - sl_pct) if d == "LONG" else entry_px * (1.0 + sl_pct)
        tp_px = entry_px * (1.0 + sl_pct * tp_mult) if d == "LONG" else entry_px * (1.0 - sl_pct * tp_mult)

        if (d == "LONG" and sl_px > ema28_15[i]) or (d == "SHORT" and sl_px < ema28_15[i]):
            i += 1
            continue

        res, exit_i = simulate_trade(k15, i, d, entry_px, sl_px, tp_px, tp_mult, timeout_bars=2)
        if res:
            trades.append(res)
            if res["status"] == "SL":
                cooldown_until_ms = k15["t"][exit_i] + 8 * 3_600_000
        i = max(i + 1, exit_i + 1)
    return trades

# ==============================================================================
# SOLUSI 3: M1 1H SWING (EKSEKUSI DI 1H, KOMPAS 4H, BEBAN FEE RENDAH)
# ==============================================================================
def backtest_1h_swing(k4h, k1h, btc_1h, tp_mult):
    c4 = k4h["c"]
    o1, h1, l1, c1, v1 = k1h["o"], k1h["h"], k1h["l"], k1h["c"], k1h["v"]

    ema20_4h = ema_series(c4, 20)
    adx_4h, pdi_4h, mdi_4h = adx_di_series(k4h["h"], k4h["l"], c4, 14)

    ema7_1h = ema_series(c1, 7)
    ema14_1h = ema_series(c1, 14)
    ema20_1h = ema_series(c1, 20)
    ema28_1h = ema_series(c1, 28)
    ema50_1h = ema_series(c1, 50)
    atr_1h = atr_series(h1, l1, c1, 14)
    rsi_1h = rsi_series(c1, 14)
    adx_1h, _, _ = adx_di_series(h1, l1, c1, 14)

    b_ema7_1h = ema_series(btc_1h["c"], 7)
    b_ema14_1h = ema_series(btc_1h["c"], 14)
    b_adx_1h, _, _ = adx_di_series(btc_1h["h"], btc_1h["l"], btc_1h["c"], 14)

    trades = []
    i = 60
    cooldown_until_ms = 0

    while i < len(c1) - 3:
        ts_now = k1h["t"][i]
        if ts_now < cooldown_until_ms:
            i += 1
            continue

        i4 = bisect.bisect_right(k4h["t"], ts_now) - 1
        ib1 = bisect.bisect_right(btc_1h["t"], ts_now) - 1
        if i4 < 30 or ib1 < 30:
            i += 1
            continue
        if any(x is None for x in (ema20_4h[i4], ema7_1h[i], ema14_1h[i], ema20_1h[i], ema28_1h[i], ema50_1h[i], atr_1h[i])):
            i += 1
            continue

        # Kompas Makro 4H
        if adx_4h[i4] < 20.0 or chop_at(k4h["h"], k4h["l"], c4, i4, 14) > 55.0:
            i += 1
            continue

        price = c1[i]
        atr = atr_1h[i] or (price * 0.01)
        if price > ema20_4h[i4] and price > ema50_1h[i] and pdi_4h[i4] > mdi_4h[i4]:
            d = "LONG"
        elif price < ema20_4h[i4] and price < ema50_1h[i] and mdi_4h[i4] > pdi_4h[i4]:
            d = "SHORT"
        else:
            i += 1
            continue

        # Searah BTC 1H
        b_bull = btc_1h["c"][ib1] > b_ema14_1h[ib1] and b_ema7_1h[ib1] >= b_ema14_1h[ib1]
        b_bear = btc_1h["c"][ib1] < b_ema14_1h[ib1] and b_ema7_1h[ib1] <= b_ema14_1h[ib1]
        b_side = (b_adx_1h[ib1] < 18.0) or (not b_bull and not b_bear)
        searah_btc = (not b_side) and (b_bull if d == "LONG" else b_bear)

        dist_ema = min(abs(price - ema14_1h[i]), abs(price - ema20_1h[i]))
        rng = max(h1[i] - l1[i], price * 0.0001)
        strong = (
            (l1[i] >= l1[i - 1] * 0.998 and c1[i] > o1[i] and (c1[i] - l1[i]) / rng >= 0.55)
            if d == "LONG" else
            (h1[i] <= h1[i - 1] * 1.002 and c1[i] < o1[i] and (h1[i] - c1[i]) / rng >= 0.55)
        )
        reclaim = (c1[i] >= ema7_1h[i]) if d == "LONG" else (c1[i] <= ema7_1h[i])
        rsi_ok = (45 <= rsi_1h[i] <= 70) if d == "LONG" else (30 <= rsi_1h[i] <= 55)

        if not (dist_ema <= atr * 0.85 and strong and reclaim and searah_btc and rsi_ok and adx_1h[i] >= 18):
            i += 1
            continue

        entry_px = min(price, ema7_1h[i]) if d == "LONG" else max(price, ema7_1h[i])
        sl_pct = max(0.010, min(0.030, (atr * 1.5) / entry_px))
        sl_px = entry_px * (1.0 - sl_pct) if d == "LONG" else entry_px * (1.0 + sl_pct)
        tp_px = entry_px * (1.0 + sl_pct * tp_mult) if d == "LONG" else entry_px * (1.0 - sl_pct * tp_mult)

        if (d == "LONG" and sl_px > ema28_1h[i]) or (d == "SHORT" and sl_px < ema28_1h[i]):
            i += 1
            continue

        res, exit_i = simulate_trade(k1h, i, d, entry_px, sl_px, tp_px, tp_mult, timeout_bars=2)
        if res:
            trades.append(res)
            if res["status"] == "SL":
                cooldown_until_ms = k1h["t"][exit_i] + 12 * 3_600_000
        i = max(i + 1, exit_i + 1)
    return trades

def summarize(trades):
    tp = sum(1 for t in trades if t["status"] == "TP")
    sl = sum(1 for t in trades if t["status"] == "SL")
    decided = tp + sl
    wr = (tp / decided * 100.0) if decided > 0 else 0.0
    net_r = sum(t["r"] for t in trades)
    gross_w = sum(t["r"] for t in trades if t["r"] > 0)
    gross_l = abs(sum(t["r"] for t in trades if t["r"] < 0))
    pf = (gross_w / gross_l) if gross_l > 0 else 0.0
    return {"total": len(trades), "tp": tp, "sl": sl, "wr": wr, "net_r": net_r, "pf": pf}

def main():
    end_ms = int(time.time() * 1000)
    start_ms = end_ms - DAYS * 24 * 3_600_000
    print(f"📊 Memulai Backtest Solusi 2 vs Solusi 3 ({DAYS} Hari | {len(COINS)} Koin)...")

    btc_1h = fetch_klines_range("BTCUSDT", 60, start_ms - 100 * 3_600_000, end_ms)
    btc_15 = fetch_klines_range("BTCUSDT", 15, start_ms - 100 * 900_000, end_ms)
    data_map = {}
    for sym in COINS:
        print(f"  ⬇️ Mengambil data {sym}...")
        k4h = fetch_klines_range(sym, 240, start_ms - 100 * 14_400_000, end_ms)
        k1h = btc_1h if sym == "BTCUSDT" else fetch_klines_range(sym, 60, start_ms - 100 * 3_600_000, end_ms)
        k15 = btc_15 if sym == "BTCUSDT" else fetch_klines_range(sym, 15, start_ms - 100 * 900_000, end_ms)
        if k4h and k1h and k15:
            data_map[sym] = (k4h, k1h, k15)

    lines = [
        f"## 📊 UJI SOLUSI 2 vs SOLUSI 3 ({DAYS} Hari Terakhir | {len(data_map)} Koin)",
        "",
        "| Skenario | Total Trade | TP / SL | Win Rate | Profit Factor | Net Profit (R) |",
        "| :--- | :---: | :---: | :---: | :---: | :---: |",
    ]

    for code, label, tp_mult in SCENARIOS:
        all_t = []
        for sym, (k4h, k1h, k15) in data_map.items():
            if code == "S2A_15M_ADX4H":
                all_t.extend(backtest_15m_macro4h(k4h, k1h, k15, btc_15, tp_mult, check_chop4h=False))
            elif code == "S2B_15M_FULL4H":
                all_t.extend(backtest_15m_macro4h(k4h, k1h, k15, btc_15, tp_mult, check_chop4h=True))
            else:
                all_t.extend(backtest_1h_swing(k4h, k1h, btc_1h, tp_mult))
        s = summarize(all_t)
        lines.append(f"| **{label}** | {s['total']} | {s['tp']} / {s['sl']} | **{s['wr']:.1f}%** | **{s['pf']:.2f}** | **{s['net_r']:+.2f}R** |")

    report = "\n".join(lines)
    print("\n" + report)
    summary_path = os.getenv("GITHUB_STEP_SUMMARY", "").strip()
    if summary_path:
        with open(summary_path, "a", encoding="utf-8") as f:
            f.write(report + "\n")

if __name__ == "__main__":
    main()
