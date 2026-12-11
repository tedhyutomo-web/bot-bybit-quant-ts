import os
import time
import math
import json
import urllib.parse
import urllib.request

# ==============================================================================
# KONFIGURASI BACKTEST: REGIME-FILTERED & 2-LAYER SCALED (25 KOIN | 1H ONLY)
# ==============================================================================
BYBIT_BASE = os.getenv("BYBIT_API_BASE", "https://api.bybit.com").rstrip("/")
RELAY_SECRET = os.getenv("RELAY_SECRET", "").strip()
DAYS = int(os.getenv("BACKTEST_DAYS", "360"))

COINS = [
    "BTCUSDT", "ETHUSDT", "SOLUSDT", "XRPUSDT", "NEARUSDT",
    "ADAUSDT", "AVAXUSDT", "LINKUSDT", "SUIUSDT", "BNBUSDT",
]

FEE_TAKER_PCT = 0.0010  # 0.10% pulang-pergi (konservatif)

# ==============================================================================
# FETCH DATA HISTORIS BYBIT V5 (1H ONLY)
# ==============================================================================
def _headers():
    h = {"Accept": "application/json", "User-Agent": "ApexMeanRevV2/1.0"}
    if RELAY_SECRET:
        h["x-relay-secret"] = RELAY_SECRET
    return h

def fetch_klines_range(symbol, interval_min, start_ms, end_ms):
    all_rows = {}
    cur_end = end_ms
    step_ms = interval_min * 60 * 1000
    for _ in range(20):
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
            all_rows[ts] = (ts, float(r[1]), float(r[2]), float(r[3]), float(r[4]))
            if oldest_ts is None or ts < oldest_ts:
                oldest_ts = ts
        if oldest_ts is None or oldest_ts <= start_ms:
            break
        cur_end = oldest_ts - step_ms
        time.sleep(0.05)

    sorted_rows = [all_rows[k] for k in sorted(all_rows.keys())]
    if len(sorted_rows) < 220:
        return None
    return {
        "t": [x[0] for x in sorted_rows],
        "o": [x[1] for x in sorted_rows],
        "h": [x[2] for x in sorted_rows],
        "l": [x[3] for x in sorted_rows],
        "c": [x[4] for x in sorted_rows],
    }

# ==============================================================================
# INDIKATOR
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

def adx_series(h, l, c, period=14):
    n = len(c)
    adx_o = [0.0] * n
    if n < period * 2 + 2:
        return adx_o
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
    adx_s = wilder_rma(dx_vals, period)
    for idx, val in zip(dx_idx, adx_s):
        if val is not None:
            adx_o[idx] = val
    return adx_o

# ==============================================================================
# METODE 1: REGIME-FILTERED MEAN REVERSION (BB + RSI + EMA200 + ADX < 25)
# ==============================================================================
def run_regime_filtered_mr(kl, start_ms, bb_sd=2.0, rsi_low=32.0, rsi_high=68.0, sl_atr=2.0, max_adx=25.0):
    h, l, c, t = kl["h"], kl["l"], kl["c"], kl["t"]
    ema200 = ema_series(c, 200)
    rsi = rsi_series(c, 14)
    atr = atr_series(h, l, c, 14)
    adx = adx_series(h, l, c, 14)
    trades = []
    pos = None

    for i in range(205, len(c)):
        if t[i] < start_ms or ema200[i] is None or atr[i] is None:
            continue
        win = c[i - 19:i + 1]
        mid = sum(win) / 20.0
        std = math.sqrt(sum((x - mid) ** 2 for x in win) / 20.0)
        up_bb, lo_bb = mid + bb_sd * std, mid - bb_sd * std

        if pos is None:
            # Rem Rezim: Hanya masuk saat pasar tidak sedang trending/crash ekstrem
            if adx[i] >= max_adx:
                continue
            if c[i] > ema200[i] and c[i] < lo_bb and rsi[i] < rsi_low:
                risk = max(atr[i] * sl_atr, c[i] * 0.01)
                pos = {"d": "LONG", "entry": c[i], "sl": c[i] - risk, "risk": risk, "t_in": t[i]}
            elif c[i] < ema200[i] and c[i] > up_bb and rsi[i] > rsi_high:
                risk = max(atr[i] * sl_atr, c[i] * 0.01)
                pos = {"d": "SHORT", "entry": c[i], "sl": c[i] + risk, "risk": risk, "t_in": t[i]}
        else:
            is_long = pos["d"] == "LONG"
            hit_sl = (l[i] <= pos["sl"]) if is_long else (h[i] >= pos["sl"])
            hit_tp = (h[i] >= mid) if is_long else (l[i] <= mid)
            if hit_sl or hit_tp:
                exit_px = pos["sl"] if hit_sl else mid
                raw_r = ((exit_px - pos["entry"]) / pos["risk"]) if is_long else ((pos["entry"] - exit_px) / pos["risk"])
                fee_r = (FEE_TAKER_PCT * pos["entry"]) / pos["risk"]
                net_r = raw_r - fee_r
                hold_h = (t[i] - pos["t_in"]) / 3_600_000.0
                trades.append({"status": "TP" if net_r > 0 else "SL", "r": net_r, "hold_h": hold_h, "t_out": t[i]})
                pos = None
    return trades

# ==============================================================================
# METODE 2: 2-LAYER SCALED MEAN REVERSION (50% @ BB 2.0 + 50% @ BB 3.0)
# ==============================================================================
def run_2layer_scaled_mr(kl, start_ms, use_adx_filter=False, max_adx=25.0, btc_kl=None):
    h, l, c, t = kl["h"], kl["l"], kl["c"], kl["t"]
    ema200 = ema_series(c, 200)
    rsi = rsi_series(c, 14)
    atr = atr_series(h, l, c, 14)
    adx = adx_series(h, l, c, 14)
    btc_t_map = {ts: idx for idx, ts in enumerate(btc_kl["t"])} if btc_kl else {}
    trades = []
    pos = None

    for i in range(205, len(c)):
        if t[i] < start_ms or ema200[i] is None or atr[i] is None:
            continue
        win = c[i - 19:i + 1]
        mid = sum(win) / 20.0
        std = math.sqrt(sum((x - mid) ** 2 for x in win) / 20.0)
        up2, lo2 = mid + 2.0 * std, mid - 2.0 * std
        up3, lo3 = mid + 3.0 * std, mid - 3.0 * std

        if pos is None:
            if use_adx_filter and adx[i] >= max_adx:
                continue

            # Rem Crash/Pump BTC 4 Jam (>= 2.5%)
            btc_crash, btc_pump = False, False
            if btc_kl:
                bi = btc_t_map.get(t[i])
                if bi is not None and bi >= 4:
                    btc_chg_4h = (btc_kl["c"][bi] - btc_kl["c"][bi - 4]) / btc_kl["c"][bi - 4]
                    btc_crash = btc_chg_4h <= -0.025
                    btc_pump = btc_chg_4h >= 0.025

            if (not btc_crash) and c[i] > ema200[i] and c[i] < lo2 and rsi[i] < 32.0:
                sl_dist = max(atr[i] * 3.0, c[i] * 0.015)
                pos = {
                    "d": "LONG", "e1": c[i], "e2": None, "avg": c[i],
                    "sl": c[i] - sl_dist, "sl_dist": sl_dist, "layers": 1, "t_in": t[i]
                }
            elif (not btc_pump) and c[i] < ema200[i] and c[i] > up2 and rsi[i] > 68.0:
                sl_dist = max(atr[i] * 3.0, c[i] * 0.015)
                pos = {
                    "d": "SHORT", "e1": c[i], "e2": None, "avg": c[i],
                    "sl": c[i] + sl_dist, "sl_dist": sl_dist, "layers": 1, "t_in": t[i]
                }
        else:
            is_long = pos["d"] == "LONG"
            # Cek apakah Layer 2 (BB 3.0) terisi sebelum SL
            if pos["layers"] == 1:
                if is_long and l[i] <= lo3 and lo3 > pos["sl"]:
                    pos["e2"] = lo3
                    pos["avg"] = (pos["e1"] + lo3) / 2.0
                    pos["layers"] = 2
                elif (not is_long) and h[i] >= up3 and up3 < pos["sl"]:
                    pos["e2"] = up3
                    pos["avg"] = (pos["e1"] + up3) / 2.0
                    pos["layers"] = 2

            hit_sl = (l[i] <= pos["sl"]) if is_long else (h[i] >= pos["sl"])
            hit_tp = (h[i] >= mid) if is_long else (l[i] <= mid)

            if hit_sl or hit_tp:
                exit_px = pos["sl"] if hit_sl else mid
                # Normalisasi R: 1 Layer = 0.5x size, 2 Layer = 1.0x size (maks rugi tetap ~1.0R)
                size_mult = 0.5 if pos["layers"] == 1 else 1.0
                raw_r = (((exit_px - pos["avg"]) / pos["sl_dist"]) if is_long else ((pos["avg"] - exit_px) / pos["sl_dist"])) * size_mult
                fee_r = ((FEE_TAKER_PCT * pos["avg"]) / pos["sl_dist"]) * size_mult
                net_r = raw_r - fee_r
                hold_h = (t[i] - pos["t_in"]) / 3_600_000.0
                trades.append({"status": "TP" if net_r > 0 else "SL", "r": net_r, "hold_h": hold_h, "t_out": t[i]})
                pos = None
    return trades

def summarize(trades, days):
    trades_sorted = sorted(trades, key=lambda x: x["t_out"])
    tp = sum(1 for x in trades_sorted if x["status"] == "TP")
    sl = sum(1 for x in trades_sorted if x["status"] == "SL")
    decided = tp + sl
    wr = (tp / decided * 100.0) if decided > 0 else 0.0
    net_r = sum(x["r"] for x in trades_sorted)
    gross_w = sum(x["r"] for x in trades_sorted if x["r"] > 0)
    gross_l = abs(sum(x["r"] for x in trades_sorted if x["r"] < 0))
    pf = (gross_w / gross_l) if gross_l > 0 else 0.0
    per_week = len(trades_sorted) / max(1.0, days / 7.0)
    avg_hold = (sum(x["hold_h"] for x in trades_sorted) / len(trades_sorted)) if trades_sorted else 0.0

    max_sl_streak, cur_streak = 0, 0
    for x in trades_sorted:
        if x["status"] == "SL":
            cur_streak += 1
            if cur_streak > max_sl_streak:
                max_sl_streak = cur_streak
        else:
            cur_streak = 0

    return {
        "total": len(trades_sorted), "tp": tp, "sl": sl, "wr": wr,
        "pf": pf, "net_r": net_r, "per_week": per_week,
        "avg_hold": avg_hold, "max_sl": max_sl_streak
    }

def main():
    end_ms = int(time.time() * 1000)
    start_ms = end_ms - DAYS * 24 * 3_600_000
    print(f"🛡️ Memulai Backtest Regime-Filtered & 2-Layer Scaled ({DAYS} Hari | {len(COINS)} Koin)...")

    data_1h = {}
    for sym in COINS:
        print(f"  ⬇️ Mengambil data {sym} (1H)...")
        k1 = fetch_klines_range(sym, 60, start_ms - 220 * 3_600_000, end_ms)
        if k1:
            data_1h[sym] = k1

    btc_1h = data_1h.get("BTCUSDT")
    tests = [
        ("1. Regime-Filtered BB 2.0 (1H | ADX < 25)",           [t for k in data_1h.values() for t in run_regime_filtered_mr(k, start_ms, 2.0, 32, 68, 2.0, 25.0)]),
        ("2. Regime-Filtered BB 2.5 (1H | ADX < 25)",           [t for k in data_1h.values() for t in run_regime_filtered_mr(k, start_ms, 2.5, 28, 72, 2.5, 25.0)]),
        ("3. 2-Layer Scaled BB 2.0+3.0 (1H | No ADX)",          [t for k in data_1h.values() for t in run_2layer_scaled_mr(k, start_ms, False, 25.0)]),
        ("4. Combo: ADX < 25 + 2-Layer Scaled BB (1H)",         [t for k in data_1h.values() for t in run_2layer_scaled_mr(k, start_ms, True, 25.0)]),
        ("5. 2-Layer Scaled BB + Rem Crash BTC (1H)",           [t for k in data_1h.values() for t in run_2layer_scaled_mr(k, start_ms, False, 25.0, btc_1h)]),
        ("6. Combo: ADX < 25 + 2-Layer + Rem Crash BTC (1H)",   [t for k in data_1h.values() for t in run_2layer_scaled_mr(k, start_ms, True, 25.0, btc_1h)]),
    ]

    lines = [
        f"## 🛡️ UJI REGIME-FILTERED & 2-LAYER SCALED ({DAYS} Hari | {len(data_1h)} Koin)",
        "",
        "| Strategi | Trade/Mgg | Avg Hold | Max SL Beruntun | Win Rate | Profit Factor | Net Profit (R) |",
        "| :--- | :---: | :---: | :---: | :---: | :---: | :---: |",
    ]
    for label, trs in tests:
        s = summarize(trs, DAYS)
        lines.append(
            f"| **{label}** | {s['per_week']:.1f}x | {s['avg_hold']:.1f} jam | {s['max_sl']}x | **{s['wr']:.1f}%** | **{s['pf']:.2f}** | **{s['net_r']:+.2f}R** |"
        )

    report = "\n".join(lines)
    print("\n" + report)
    summary_path = os.getenv("GITHUB_STEP_SUMMARY", "").strip()
    if summary_path:
        with open(summary_path, "a", encoding="utf-8") as f:
            f.write(report + "\n")

if __name__ == "__main__":
    main()
