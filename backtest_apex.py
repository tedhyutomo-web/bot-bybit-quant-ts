import os
import time
import math
import json
import urllib.parse
import urllib.request

# ==============================================================================
# KONFIGURASI BACKTEST: 4 STRATEGI LEGENDARIS (90 / 180 / 270 HARI)
# ==============================================================================
BYBIT_BASE = os.getenv("BYBIT_API_BASE", "https://api.bybit.com").rstrip("/")
RELAY_SECRET = os.getenv("RELAY_SECRET", "").strip()
DAYS = int(os.getenv("BACKTEST_DAYS", "270"))
COINS = [
    "BTCUSDT", "ETHUSDT", "SOLUSDT", "XRPUSDT", "NEARUSDT",
    "ADAUSDT", "AVAXUSDT", "LINKUSDT", "SUIUSDT", "BNBUSDT",
]
FEE_SLIPPAGE_PCT = 0.0010  # 0.10% pulang-pergi

# ==============================================================================
# FETCH DATA HISTORIS BYBIT V5
# ==============================================================================
def _headers():
    h = {"Accept": "application/json", "User-Agent": "ApexLegendaryBacktest/1.0"}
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
            all_rows[ts] = (ts, float(r[1]), float(r[2]), float(r[3]), float(r[4]))
            if oldest_ts is None or ts < oldest_ts:
                oldest_ts = ts
        if oldest_ts is None or oldest_ts <= start_ms:
            break
        cur_end = oldest_ts - step_ms
        time.sleep(0.08)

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

def supertrend_series(h, l, c, period=10, mult=3.0):
    n = len(c)
    atr = atr_series(h, l, c, period)
    st_dir = [0] * n   # 1 = Bull, -1 = Bear
    st_val = [None] * n
    upper = [0.0] * n
    lower = [0.0] * n

    for i in range(period, n):
        if atr[i] is None:
            continue
        hl2 = (h[i] + l[i]) / 2.0
        basic_u = hl2 + mult * atr[i]
        basic_l = hl2 - mult * atr[i]

        if i == period or st_val[i - 1] is None:
            upper[i], lower[i] = basic_u, basic_l
            st_dir[i] = 1 if c[i] >= hl2 else -1
            st_val[i] = lower[i] if st_dir[i] == 1 else upper[i]
            continue

        upper[i] = basic_u if (basic_u < upper[i - 1] or c[i - 1] > upper[i - 1]) else upper[i - 1]
        lower[i] = basic_l if (basic_l > lower[i - 1] or c[i - 1] < lower[i - 1]) else lower[i - 1]

        if st_dir[i - 1] == 1:
            st_dir[i] = -1 if c[i] < lower[i] else 1
        else:
            st_dir[i] = 1 if c[i] > upper[i] else -1
        st_val[i] = lower[i] if st_dir[i] == 1 else upper[i]
    return st_dir, st_val, atr

# ==============================================================================
# 1. TURTLE TRADING (DONCHIAN 20/10 BREAKOUT 4H)
# ==============================================================================
def run_turtle_4h(kl, start_ms):
    h, l, c, t = kl["h"], kl["l"], kl["c"], kl["t"]
    atr = atr_series(h, l, c, 20)
    trades = []
    pos = None

    for i in range(25, len(c)):
        if t[i] < start_ms or atr[i] is None:
            continue
        if pos is None:
            hi20 = max(h[i - 20:i])
            lo20 = min(l[i - 20:i])
            if c[i] > hi20:
                risk = max(atr[i] * 2.0, c[i] * 0.01)
                pos = {"d": "LONG", "entry": c[i], "sl": c[i] - risk, "risk": risk}
            elif c[i] < lo20:
                risk = max(atr[i] * 2.0, c[i] * 0.01)
                pos = {"d": "SHORT", "entry": c[i], "sl": c[i] + risk, "risk": risk}
        else:
            is_long = pos["d"] == "LONG"
            hit_sl = (l[i] <= pos["sl"]) if is_long else (h[i] >= pos["sl"])
            lo10 = min(l[i - 10:i])
            hi10 = max(h[i - 10:i])
            hit_trail = (c[i] < lo10) if is_long else (c[i] > hi10)

            if hit_sl or hit_trail:
                exit_px = pos["sl"] if hit_sl else c[i]
                raw_r = ((exit_px - pos["entry"]) / pos["risk"]) if is_long else ((pos["entry"] - exit_px) / pos["risk"])
                fee_r = (FEE_SLIPPAGE_PCT * pos["entry"]) / pos["risk"]
                net_r = raw_r - fee_r
                trades.append({"status": "TP" if net_r > 0 else "SL", "r": net_r})
                pos = None
    return trades

# ==============================================================================
# 2 & 3. SUPERTREND (10, 3) + EMA200 (4H & 1H)
# ==============================================================================
def run_supertrend(kl, start_ms):
    h, l, c, t = kl["h"], kl["l"], kl["c"], kl["t"]
    ema200 = ema_series(c, 200)
    st_dir, st_val, atr = supertrend_series(h, l, c, 10, 3.0)
    trades = []
    pos = None

    for i in range(205, len(c)):
        if t[i] < start_ms or ema200[i] is None or st_val[i] is None or atr[i] is None:
            continue
        if pos is None:
            flip_bull = (st_dir[i] == 1 and st_dir[i - 1] == -1 and c[i] > ema200[i])
            flip_bear = (st_dir[i] == -1 and st_dir[i - 1] == 1 and c[i] < ema200[i])
            if flip_bull:
                risk = max(abs(c[i] - st_val[i]), atr[i] * 1.5, c[i] * 0.01)
                pos = {"d": "LONG", "entry": c[i], "sl": c[i] - risk, "risk": risk}
            elif flip_bear:
                risk = max(abs(st_val[i] - c[i]), atr[i] * 1.5, c[i] * 0.01)
                pos = {"d": "SHORT", "entry": c[i], "sl": c[i] + risk, "risk": risk}
        else:
            is_long = pos["d"] == "LONG"
            hit_sl = (l[i] <= pos["sl"]) if is_long else (h[i] >= pos["sl"])
            flip_exit = (st_dir[i] == -1) if is_long else (st_dir[i] == 1)
            if hit_sl or flip_exit:
                exit_px = pos["sl"] if hit_sl else c[i]
                raw_r = ((exit_px - pos["entry"]) / pos["risk"]) if is_long else ((pos["entry"] - exit_px) / pos["risk"])
                fee_r = (FEE_SLIPPAGE_PCT * pos["entry"]) / pos["risk"]
                net_r = raw_r - fee_r
                trades.append({"status": "TP" if net_r > 0 else "SL", "r": net_r})
                pos = None
    return trades

# ==============================================================================
# 4. MEAN REVERSION (BB 20,2 + RSI 14 + EMA200 1H)
# ==============================================================================
def run_mean_reversion_1h(kl, start_ms):
    h, l, c, t = kl["h"], kl["l"], kl["c"], kl["t"]
    ema200 = ema_series(c, 200)
    rsi = rsi_series(c, 14)
    atr = atr_series(h, l, c, 14)
    trades = []
    pos = None

    for i in range(205, len(c)):
        if t[i] < start_ms or ema200[i] is None or atr[i] is None:
            continue
        win = c[i - 19:i + 1]
        mid = sum(win) / 20.0
        std = math.sqrt(sum((x - mid) ** 2 for x in win) / 20.0)
        up_bb, lo_bb = mid + 2.0 * std, mid - 2.0 * std

        if pos is None:
            if c[i] > ema200[i] and c[i] < lo_bb and rsi[i] < 32.0:
                risk = max(atr[i] * 2.0, c[i] * 0.01)
                pos = {"d": "LONG", "entry": c[i], "sl": c[i] - risk, "risk": risk}
            elif c[i] < ema200[i] and c[i] > up_bb and rsi[i] > 68.0:
                risk = max(atr[i] * 2.0, c[i] * 0.01)
                pos = {"d": "SHORT", "entry": c[i], "sl": c[i] + risk, "risk": risk}
        else:
            is_long = pos["d"] == "LONG"
            hit_sl = (l[i] <= pos["sl"]) if is_long else (h[i] >= pos["sl"])
            hit_tp = (h[i] >= mid) if is_long else (l[i] <= mid)
            if hit_sl or hit_tp:
                exit_px = pos["sl"] if hit_sl else mid
                raw_r = ((exit_px - pos["entry"]) / pos["risk"]) if is_long else ((pos["entry"] - exit_px) / pos["risk"])
                fee_r = (FEE_SLIPPAGE_PCT * pos["entry"]) / pos["risk"]
                net_r = raw_r - fee_r
                trades.append({"status": "TP" if net_r > 0 else "SL", "r": net_r})
                pos = None
    return trades

def summarize(trades):
    tp = sum(1 for x in trades if x["status"] == "TP")
    sl = sum(1 for x in trades if x["status"] == "SL")
    decided = tp + sl
    wr = (tp / decided * 100.0) if decided > 0 else 0.0
    net_r = sum(x["r"] for x in trades)
    gross_w = sum(x["r"] for x in trades if x["r"] > 0)
    gross_l = abs(sum(x["r"] for x in trades if x["r"] < 0))
    pf = (gross_w / gross_l) if gross_l > 0 else 0.0
    return {"total": len(trades), "tp": tp, "sl": sl, "wr": wr, "net_r": net_r, "pf": pf}

def main():
    end_ms = int(time.time() * 1000)
    start_ms = end_ms - DAYS * 24 * 3_600_000
    print(f"🏆 Memulai Backtest 4 Strategi Legendaris ({DAYS} Hari | {len(COINS)} Koin)...")

    data_4h, data_1h, data_15m = {}, {}, {}
    for sym in COINS:
        print(f"  ⬇️ Mengambil data {sym} (4H, 1H, 15m)...")
        k4 = fetch_klines_range(sym, 240, start_ms - 220 * 14_400_000, end_ms)
        k1 = fetch_klines_range(sym, 60, start_ms - 220 * 3_600_000, end_ms)
        k15 = fetch_klines_range(sym, 15, start_ms - 220 * 900_000, end_ms)
        if k4: data_4h[sym] = k4
        if k1: data_1h[sym] = k1
        if k15: data_15m[sym] = k15

    tests = [
        ("1. Turtle Trading (Donchian 20/10 — 4H)",        [t for k in data_4h.values() for t in run_turtle_4h(k, start_ms)]),
        ("2. Supertrend (10,3) + EMA200 — 4H",             [t for k in data_4h.values() for t in run_supertrend(k, start_ms)]),
        ("3. Supertrend (10,3) + EMA200 — 1H",             [t for k in data_1h.values() for t in run_supertrend(k, start_ms)]),
        ("4. Mean Reversion (BB 20,2 + RSI + EMA200 1H)",  [t for k in data_1h.values() for t in run_mean_reversion_1h(k, start_ms)]),
        ("5. Turtle Trading (Donchian 20/10 — 15m)",       [t for k in data_15m.values() for t in run_turtle_4h(k, start_ms)]),
        ("6. Supertrend (10,3) + EMA200 — 15m",            [t for k in data_15m.values() for t in run_supertrend(k, start_ms)]),
        ("7. Mean Reversion (BB 20,2 + RSI + EMA200 15m)", [t for k in data_15m.values() for t in run_mean_reversion_1h(k, start_ms)]),
    ]

    lines = [
        f"## 🏆 UJI 4 STRATEGI LEGENDARIS ({DAYS} Hari Terakhir | 10 Koin)",
        "",
        "| Strategi | Total Trade | TP / SL | Win Rate | Profit Factor | Net Profit (R) |",
        "| :--- | :---: | :---: | :---: | :---: | :---: |",
    ]
    for label, trs in tests:
        s = summarize(trs)
        lines.append(f"| **{label}** | {s['total']} | {s['tp']} / {s['sl']} | **{s['wr']:.1f}%** | **{s['pf']:.2f}** | **{s['net_r']:+.2f}R** |")

    report = "\n".join(lines)
    print("\n" + report)
    summary_path = os.getenv("GITHUB_STEP_SUMMARY", "").strip()
    if summary_path:
        with open(summary_path, "a", encoding="utf-8") as f:
            f.write(report + "\n")

if __name__ == "__main__":
    main()
