import os
import time
import math
import json
import bisect
import urllib.parse
import urllib.request
from datetime import datetime, timedelta, timezone

# ==============================================================================
# KONFIGURASI BACKTEST (3 BULAN / 90 HARI)
# ==============================================================================
BYBIT_BASE = os.getenv("BYBIT_API_BASE", "https://api.bybit.com").rstrip("/")
RELAY_SECRET = os.getenv("RELAY_SECRET", "").strip()
DAYS = int(os.getenv("BACKTEST_DAYS", "90"))
COINS = [
    "BTCUSDT", "ETHUSDT", "SOLUSDT", "XRPUSDT", "NEARUSDT",
    "ADAUSDT", "AVAXUSDT", "LINKUSDT", "SUIUSDT", "BNBUSDT",
]

FEE_SLIPPAGE_PCT = 0.0010   # 0.10% pulang-pergi (konservatif)
SL_FLOOR_PCT = 0.005        # Floor SL 0.50%
TIMEOUT_CANDLES_15M = 2     # 30 menit (2 candle 15m)
MISSED_TRAIN_PCT = 0.012    # 1.20% batal antre

SCENARIOS = [
    ("A_EMA7",        "EMA7 (Live Saat Ini)"),
    ("B_MID_7_14",    "Tengah (EMA7+EMA14)/2"),
    ("C_EMA7_SKIP28", "EMA7 + Skip SL dlm EMA28"),
    ("D_EMA14",       "EMA14 (Jangkar Dalam)"),
]

# ==============================================================================
# FETCH DATA HISTORIS BYBIT V5 (PAGINATION 90 HARI)
# ==============================================================================
def _headers():
    h = {"Accept": "application/json", "User-Agent": "ApexBacktest/1.0"}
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
# INDIKATOR PRECOMPUTED (CEPAT UNTUK 90 HARI)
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

def zscore_at(c, idx, period=20):
    if idx < period - 1:
        return 0.0
    win = c[idx - period + 1:idx + 1]
    mean = sum(win) / float(period)
    std = math.sqrt(sum((x - mean) ** 2 for x in win) / float(period))
    return (c[idx] - mean) / std if std > 1e-12 else 0.0

# ==============================================================================
# SIMULASI TRADE & EVALUASI SKENARIO
# ==============================================================================
def simulate_trade(k15, start_i, direction, entry_px, sl_px, tp_px):
    is_long = direction == "LONG"
    # 1. Fase Antre Limit Order (Maks 2 candle 15m = 30 menit)
    filled_i = None
    for j in range(start_i + 1, min(len(k15["c"]), start_i + 1 + TIMEOUT_CANDLES_15M)):
        hi, lo, cl = k15["h"][j], k15["l"][j], k15["c"][j]
        if (is_long and lo <= entry_px) or ((not is_long) and hi >= entry_px):
            filled_i = j
            break
        away = ((cl - entry_px) / entry_px) if is_long else ((entry_px - cl) / entry_px)
        if away >= MISSED_TRAIN_PCT:
            return None, start_i + 1
    if filled_i is None:
        return None, start_i + TIMEOUT_CANDLES_15M

    # 2. Fase Posisi Aktif (Pesimistis: cek SL dulu, lalu TP, lalu BE+ 0.85R -> +0.15R)
    init_risk = abs(entry_px - sl_px)
    cur_sl = sl_px
    be_active = False

    for j in range(filled_i + 1, len(k15["c"])):
        hi, lo = k15["h"][j], k15["l"][j]
        hit_sl = (lo <= cur_sl) if is_long else (hi >= cur_sl)
        hit_tp = (hi >= tp_px) if is_long else (lo <= tp_px)

        if hit_sl:
            status = "BE" if be_active else "SL"
            raw_r = ((cur_sl - entry_px) / init_risk) if is_long else ((entry_px - cur_sl) / init_risk)
            fee_r = (FEE_SLIPPAGE_PCT * entry_px) / init_risk
            return {"status": status, "r": raw_r - fee_r}, j
        if hit_tp:
            fee_r = (FEE_SLIPPAGE_PCT * entry_px) / init_risk
            return {"status": "TP", "r": 1.65 - fee_r}, j

        if not be_active:
            peak_dist = (hi - entry_px) if is_long else (entry_px - lo)
            if peak_dist >= init_risk * 0.85:
                lock_d = max(init_risk * 0.15, entry_px * 0.0015)
                cur_sl = (entry_px + lock_d) if is_long else (entry_px - lock_d)
                be_active = True

    return None, len(k15["c"]) - 1

def backtest_coin(sym, k4h, k1h, k15, btc_1h, btc_15, scen_code):
    c4, c1 = k4h["c"], k1h["c"]
    o15, h15, l15, c15, v15 = k15["o"], k15["h"], k15["l"], k15["c"], k15["v"]

    ema20_4h = ema_series(c4, 20)
    ema50_1h = ema_series(c1, 50)
    adx_1h, pdi_1h, mdi_1h = adx_di_series(k1h["h"], k1h["l"], c1, 14)

    ema7_15 = ema_series(c15, 7)
    ema14_15 = ema_series(c15, 14)
    ema20_15 = ema_series(c15, 20)
    ema28_15 = ema_series(c15, 28)
    atr_15 = atr_series(h15, l15, c15, 14)
    atr_5_15 = atr_series(h15, l15, c15, 5)
    atr_20_15 = atr_series(h15, l15, c15, 20)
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
        ib1 = bisect.bisect_right(btc_1h["t"], ts_now) - 1
        if i4 < 25 or i1 < 55 or ib15 < 30 or ib1 < 25:
            i += 1
            continue
        if any(x is None for x in (ema20_4h[i4], ema50_1h[i1], ema7_15[i], ema14_15[i], ema20_15[i], ema28_15[i], atr_15[i])):
            i += 1
            continue

        price = c15[i]
        atr = atr_15[i] or (price * 0.005)
        chop1 = chop_at(k1h["h"], k1h["l"], c1, i1, 14)
        er1 = er_at(c1, i1, 10)
        adx1 = adx_1h[i1]

        # RS vs BTC 1H
        rs_roc = ((c1[i1] / max(1e-12, btc_1h["c"][ib1])) - (c1[i1 - 20] / max(1e-12, btc_1h["c"][ib1 - 20]))) / max(1e-12, (c1[i1 - 20] / max(1e-12, btc_1h["c"][ib1 - 20])))

        # BTC 15m rezim
        b_bull = btc_15["c"][ib15] > b_ema14_15[ib15] and b_ema7_15[ib15] >= b_ema14_15[ib15]
        b_bear = btc_15["c"][ib15] < b_ema14_15[ib15] and b_ema7_15[ib15] <= b_ema14_15[ib15]
        b_chop = chop_at(btc_15["h"], btc_15["l"], btc_15["c"], ib15, 14)
        b_side = (b_adx_15[ib15] < 20.0) or (b_chop > 55.0) or (not b_bull and not b_bear)

        sig = None
        # --- CEK MESIN 1 ---
        m1_dir = None
        if adx1 >= 18 and chop1 <= 55 and er1 >= 0.25:
            if price > ema20_4h[i4] and price > ema50_1h[i1] and pdi_1h[i1] > mdi_1h[i1]:
                m1_dir = "LONG"
            elif price < ema20_4h[i4] and price < ema50_1h[i1] and mdi_1h[i1] > pdi_1h[i1]:
                m1_dir = "SHORT"

        if m1_dir:
            dist_ema = min(abs(price - ema14_15[i]), abs(price - ema20_15[i]))
            rng = max(h15[i] - l15[i], price * 0.0001)
            strong = (
                (l15[i] >= l15[i - 1] * 0.999 and c15[i] > o15[i] and (c15[i] - l15[i]) / rng >= 0.60)
                if m1_dir == "LONG" else
                (h15[i] <= h15[i - 1] * 1.001 and c15[i] < o15[i] and (h15[i] - c15[i]) / rng >= 0.60)
            )
            reclaim = (c15[i] >= ema7_15[i]) if m1_dir == "LONG" else (c15[i] <= ema7_15[i])
            searah_btc = (not b_side) and (b_bull if m1_dir == "LONG" else b_bear)

            if dist_ema <= atr * 0.85 and strong and reclaim and searah_btc:
                score = (20 if adx_15[i] >= 25 else (14 if adx_15[i] >= 20 else 8))
                rsi = rsi_15[i]
                score += (15 if (45 <= rsi <= 68 if m1_dir == "LONG" else 32 <= rsi <= 55) else 8)
                score += (10 if dist_ema <= atr * 0.45 else 5)
                score += 18  # RS + spread rata-rata
                avg_v = sum(v15[i - 20:i]) / 20.0
                rel_v = v15[i] / max(1e-9, avg_v)
                score += (12 if rel_v >= 1.0 else (8 if rel_v >= 0.6 else 4))
                score += 10
                if score >= 75:
                    sig = ("M1", m1_dir, 1.3, 0.018)

        # --- CEK MESIN 2A & 2B (Jika M1 tidak masuk) ---
        if sig is None and ema7_15[i - 3] is not None and ema28_15[i - 3] is not None:
            bull_now = ema7_15[i] > ema14_15[i] > ema28_15[i]
            bear_now = ema7_15[i] < ema14_15[i] < ema28_15[i]
            fresh_bull = bull_now and not (ema7_15[i - 3] > ema14_15[i - 3] > ema28_15[i - 3])
            fresh_bear = bear_now and not (ema7_15[i - 3] < ema14_15[i - 3] < ema28_15[i - 3])
            ver = (atr_5_15[i] / atr_20_15[i]) if (atr_5_15[i] and atr_20_15[i]) else 1.0
            avg_v = sum(v15[i - 20:i]) / 20.0
            rel_v = v15[i] / max(1e-9, avg_v)
            rng = max(h15[i] - l15[i], price * 0.0001)
            body_p = abs(c15[i] - o15[i]) / rng

            # Mode 2A
            eti_dir = "LONG" if fresh_bull else ("SHORT" if fresh_bear else None)
            if eti_dir:
                m_brk = (c15[i] > max(h15[i - 4:i])) if eti_dir == "LONG" else (c15[i] < min(l15[i - 4:i]))
                rsi_ok = (52 <= rsi_15[i] <= 68) if eti_dir == "LONG" else (32 <= rsi_15[i] <= 48)
                c_ok = (c15[i] > o15[i]) if eti_dir == "LONG" else (c15[i] < o15[i])
                headwind = (b_adx_15[ib15] >= 22.0) and ((eti_dir == "LONG" and b_bear) or (eti_dir == "SHORT" and b_bull))
                if m_brk and rsi_ok and c_ok and body_p >= 0.58 and rel_v >= 1.20 and abs(price - ema14_15[i]) / atr <= 1.35 and ver >= 1.05 and not headwind:
                    sig = ("M2A", eti_dir, 1.15, 0.016)

            # Mode 2B
            if sig is None:
                bw_dir = "LONG" if bull_now else ("SHORT" if bear_now else None)
                if bw_dir and adx_15[i] >= 24.0 and er_at(c15, i, 10) >= 0.35 and ver >= 1.05:
                    z = zscore_at(c15, i, 20)
                    z_ok = (1.0 <= z <= 2.35) if bw_dir == "LONG" else (-2.35 <= z <= -1.0)
                    rsi_bw = (58 <= rsi_15[i] <= 80) if bw_dir == "LONG" else (20 <= rsi_15[i] <= 42)
                    c_ok = (c15[i] > o15[i]) if bw_dir == "LONG" else (c15[i] < o15[i])
                    headwind = (b_adx_15[ib15] >= 22.0) and ((bw_dir == "LONG" and b_bear) or (bw_dir == "SHORT" and b_bull))
                    if z_ok and rsi_bw and c_ok and abs(price - ema7_15[i]) / atr <= 0.85 and rel_v >= 1.00 and not headwind:
                        sig = ("M2B", bw_dir, 1.15, 0.016)

        if sig is None:
            i += 1
            continue

        eng, d, atr_mult, sl_cap = sig
        # --- TENTUKAN JANGKAR SESUAI SKENARIO ---
        if scen_code == "B_MID_7_14":
            anchor = (ema7_15[i] + ema14_15[i]) / 2.0
        elif scen_code == "D_EMA14":
            anchor = ema14_15[i]
        else:
            anchor = ema7_15[i]

        entry_px = min(price, anchor) if d == "LONG" else max(price, anchor)
        sl_pct = max(SL_FLOOR_PCT, min(sl_cap, (atr * atr_mult) / entry_px))
        sl_px = entry_px * (1.0 - sl_pct) if d == "LONG" else entry_px * (1.0 + sl_pct)
        tp_px = entry_px * (1.0 + sl_pct * 1.65) if d == "LONG" else entry_px * (1.0 - sl_pct * 1.65)

        # Skenario C: Skip jika SL jatuh di dalam area EMA28
        if scen_code == "C_EMA7_SKIP28":
            if (d == "LONG" and sl_px > ema28_15[i]) or (d == "SHORT" and sl_px < ema28_15[i]):
                i += 1
                continue

        res, exit_i = simulate_trade(k15, i, d, entry_px, sl_px, tp_px)
        if res:
            trades.append({"engine": eng, "status": res["status"], "r": res["r"]})
            if res["status"] == "SL":
                cooldown_until_ms = k15["t"][exit_i] + 8 * 3_600_000  # Cooldown SL 8 jam
        i = max(i + 1, exit_i + 1)

    return trades

def summarize(trades):
    tp = sum(1 for t in trades if t["status"] == "TP")
    sl = sum(1 for t in trades if t["status"] == "SL")
    be = sum(1 for t in trades if t["status"] == "BE")
    decided = tp + sl
    wr = (tp / decided * 100.0) if decided > 0 else 0.0
    net_r = sum(t["r"] for t in trades)
    gross_w = sum(t["r"] for t in trades if t["r"] > 0)
    gross_l = abs(sum(t["r"] for t in trades if t["r"] < 0))
    pf = (gross_w / gross_l) if gross_l > 0 else 0.0
    return {"total": len(trades), "tp": tp, "sl": sl, "be": be, "wr": wr, "net_r": net_r, "pf": pf}

def main():
    end_ms = int(time.time() * 1000)
    start_ms = end_ms - DAYS * 24 * 3_600_000
    print(f"📊 Memulai Backtest APEX V3 ({DAYS} Hari | {len(COINS)} Koin)...")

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
        f"## 📊 HASIL BACKTEST APEX V3 ({DAYS} Hari Terakhir | {len(data_map)} Koin)",
        "",
        "| Skenario | Total Trade | TP / SL / BE | Win Rate (No BE) | Profit Factor | Net Profit (R) |",
        "| :--- | :---: | :---: | :---: | :---: | :---: |",
    ]

    for code, label in SCENARIOS:
        all_t = []
        for sym, (k4h, k1h, k15) in data_map.items():
            all_t.extend(backtest_coin(sym, k4h, k1h, k15, btc_1h, btc_15, code))
        s = summarize(all_t)
        lines.append(f"| **{label}** | {s['total']} | {s['tp']} / {s['sl']} / {s['be']} | **{s['wr']:.1f}%** | {s['pf']:.2f} | **{s['net_r']:+.2f}R** |")

        # Rincian per mesin
        for eng in ("M1", "M2A", "M2B"):
            se = summarize([t for t in all_t if t["engine"] == eng])
            lines.append(f"| ↳ *{eng}* | {se['total']} | {se['tp']} / {se['sl']} / {se['be']} | {se['wr']:.1f}% | {se['pf']:.2f} | {se['net_r']:+.2f}R |")

    report = "\n".join(lines)
    print("\n" + report)
    summary_path = os.getenv("GITHUB_STEP_SUMMARY", "").strip()
    if summary_path:
        with open(summary_path, "a", encoding="utf-8") as f:
            f.write(report + "\n")

if __name__ == "__main__":
    main()
