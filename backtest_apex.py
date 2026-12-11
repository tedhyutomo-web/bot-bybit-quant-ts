import os
import time
import math
import json
import urllib.parse
import urllib.request

# ==============================================================================
# KONFIGURASI BACKTEST: HIGH WIN-RATE (>70%) | 25 KOIN | 360 HARI
# ==============================================================================
BYBIT_BASE = os.getenv("BYBIT_API_BASE", "https://api.bybit.com").rstrip("/")
RELAY_SECRET = os.getenv("RELAY_SECRET", "").strip()
DAYS = int(os.getenv("BACKTEST_DAYS", "360"))

COINS = [
    "BTCUSDT", "ETHUSDT", "SOLUSDT", "XRPUSDT", "NEARUSDT",
    "ADAUSDT", "AVAXUSDT", "LINKUSDT", "SUIUSDT", "BNBUSDT",
    "DOGEUSDT", "DOTUSDT", "LTCUSDT", "UNIUSDT", "ATOMUSDT",
    "APTUSDT", "ARBUSDT", "OPUSDT", "FILUSDT", "INJUSDT",
    "TIAUSDT", "SEIUSDT", "AAVEUSDT", "TONUSDT", "FETUSDT",
]

FEE_TAKER_PCT = 0.0010   # 0.10% pulang-pergi (Taker + Slippage konservatif)
FEE_MAKER_PCT = 0.0004   # 0.04% pulang-pergi (Limit Maker PostOnly 0.02% x 2)

# ==============================================================================
# FETCH DATA HISTORIS BYBIT V5
# ==============================================================================
def _headers():
    h = {"Accept": "application/json", "User-Agent": "ApexHighWRBacktest/1.0"}
    if RELAY_SECRET:
        h["x-relay-secret"] = RELAY_SECRET
    return h

def fetch_klines_range(symbol, interval_min, start_ms, end_ms):
    all_rows = {}
    cur_end = end_ms
    step_ms = interval_min * 60 * 1000
    for _ in range(45):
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
        time.sleep(0.06)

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

# ==============================================================================
# 1. CONNORS RSI-2 (1H) — PANIC FADE SEARAH EMA200, EXIT EMA5
# ==============================================================================
def run_connors_rsi2(kl, start_ms, fee_pct=FEE_TAKER_PCT):
    h, l, c, t = kl["h"], kl["l"], kl["c"], kl["t"]
    ema200 = ema_series(c, 200)
    ema5 = ema_series(c, 5)
    rsi2 = rsi_series(c, 2)
    atr = atr_series(h, l, c, 14)
    trades = []
    pos = None

    for i in range(205, len(c)):
        if t[i] < start_ms or ema200[i] is None or ema5[i] is None or atr[i] is None:
            continue
        if pos is None:
            if c[i] > ema200[i] and rsi2[i] < 10.0:
                risk = max(atr[i] * 2.5, c[i] * 0.012)
                pos = {"d": "LONG", "entry": c[i], "sl": c[i] - risk, "risk": risk, "t_in": t[i]}
            elif c[i] < ema200[i] and rsi2[i] > 90.0:
                risk = max(atr[i] * 2.5, c[i] * 0.012)
                pos = {"d": "SHORT", "entry": c[i], "sl": c[i] + risk, "risk": risk, "t_in": t[i]}
        else:
            is_long = pos["d"] == "LONG"
            hit_sl = (l[i] <= pos["sl"]) if is_long else (h[i] >= pos["sl"])
            hit_exit = (c[i] > ema5[i]) if is_long else (c[i] < ema5[i])
            if hit_sl or hit_exit:
                exit_px = pos["sl"] if hit_sl else c[i]
                raw_r = ((exit_px - pos["entry"]) / pos["risk"]) if is_long else ((pos["entry"] - exit_px) / pos["risk"])
                fee_r = (fee_pct * pos["entry"]) / pos["risk"]
                net_r = raw_r - fee_r
                hold_h = (t[i] - pos["t_in"]) / 3_600_000.0
                trades.append({"status": "TP" if net_r > 0 else "SL", "r": net_r, "hold_h": hold_h, "t_out": t[i]})
                pos = None
    return trades

# ==============================================================================
# 2, 3, 4. MEAN REVERSION / EXTREME WICK FADE (BB + RSI + EMA200)
# ==============================================================================
def run_bb_mean_reversion(kl, start_ms, bb_sd=2.0, rsi_low=32.0, rsi_high=68.0, sl_atr=2.0, fee_pct=FEE_TAKER_PCT):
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
        up_bb, lo_bb = mid + bb_sd * std, mid - bb_sd * std

        if pos is None:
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
                fee_r = (fee_pct * pos["entry"]) / pos["risk"]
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
    print(f"🎯 Memulai Backtest High Win-Rate ({DAYS} Hari | {len(COINS)} Koin)...")

    data_1h, data_15m = {}, {}
    for sym in COINS:
        print(f"  ⬇️ Mengambil data {sym} (1H & 15m)...")
        k1 = fetch_klines_range(sym, 60, start_ms - 220 * 3_600_000, end_ms)
        k15 = fetch_klines_range(sym, 15, start_ms - 220 * 900_000, end_ms)
        if k1: data_1h[sym] = k1
        if k15: data_15m[sym] = k15

    tests = [
        ("1. Connors RSI-2 (1H — Exit EMA5)",             [t for k in data_1h.values() for t in run_connors_rsi2(k, start_ms, FEE_TAKER_PCT)]),
        ("2. Mean Reversion BB 2.0 + RSI (1H — 25 Koin)", [t for k in data_1h.values() for t in run_bb_mean_reversion(k, start_ms, 2.0, 32, 68, 2.0, FEE_TAKER_PCT)]),
        ("3. Extreme Mean Rev BB 2.5 + RSI (1H)",         [t for k in data_1h.values() for t in run_bb_mean_reversion(k, start_ms, 2.5, 28, 72, 2.5, FEE_TAKER_PCT)]),
        ("4. Extreme Wick Fade BB 2.5 (15m — Maker)",     [t for k in data_15m.values() for t in run_bb_mean_reversion(k, start_ms, 2.5, 25, 75, 2.5, FEE_MAKER_PCT)]),
    ]

    lines = [
        f"## 🎯 UJI STRATEGI HIGH WIN-RATE ({DAYS} Hari | {len(data_1h)} Koin)",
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
