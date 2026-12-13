# ==============================================================================
# BACKTEST APPLE-TO-APPLE: PURE ST-1H TREND (MESIN 2 APEX DEDICATED V5)
# ==============================================================================
# - Pool Koin    : Top 7 (NEAR, ETH, SUI, XRP, BNB, LINK, AVAX)
# - Timeframe    : 1H (Entry & Exit Flip ST) + 4H (Filter EMA200)
# - Modal Awal   : $14.50 | Leverage: 10x Isolated (Liq Cap 8.5%)
# - Risiko       : 3.0% per trade | Auto DD Brake: 15% -> 0.5x Risk
# - Biaya Real   : Taker Fee 0.055% + Slippage 0.02% per sisi (0.15% round-trip)
# - Horizon Uji  : 90, 180, 270, dan 360 Hari
# ==============================================================================

import json
import math
import time
import urllib.parse
import urllib.request

BYBIT_BASE = "https://api.bybit.com"
TOP7_COINS = ["NEARUSDT", "ETHUSDT", "SUIUSDT", "XRPUSDT", "BNBUSDT", "LINKUSDT", "AVAXUSDT"]

INITIAL_CAPITAL = 14.5
LEVERAGE = 10
RISK_M2_ST = 0.03
SLOT_3_THRESHOLD = 30.0
DD_BRAKE_PCT = 0.15
MIN_ORDER_USD = 5.0
FEE_SLIP_PER_SIDE = 0.00055 + 0.0002  # 0.075% per sisi (Market Entry & Market Exit)

# ==============================================================================
# 1. TARIK DATA HISTORIS 1H BYBIT (360 HARI + WARMUP EMA200 4H)
# ==============================================================================
def fetch_klines_1h(symbol, total_bars=9600):
    all_rows = []
    end_ms = int(time.time() * 1000)
    while len(all_rows) < total_bars:
        params = urllib.parse.urlencode({
            "category": "linear", "symbol": symbol, "interval": "60",
            "limit": 1000, "end": end_ms
        })
        url = f"{BYBIT_BASE}/v5/market/kline?{params}"
        req = urllib.request.Request(url, headers={"User-Agent": "ApexBacktest/1.0"})
        try:
            with urllib.request.urlopen(req, timeout=15) as resp:
                j = json.loads(resp.read().decode())
                raw = j.get("result", {}).get("list", [])
                if not raw:
                    break
                all_rows.extend(raw)
                oldest_ts = int(raw[-1][0])
                if oldest_ts >= end_ms:
                    break
                end_ms = oldest_ts - 1
        except Exception as e:
            print(f"⚠️ Gagal tarik {symbol}: {e}")
            break
        time.sleep(0.08)

    # Urutkan kronologis (terlama -> terbaru) & hapus duplikat timestamp
    seen, clean = set(), []
    for x in reversed(all_rows):
        ts = int(x[0])
        if ts not in seen:
            seen.add(ts)
            clean.append((ts, float(x[1]), float(x[2]), float(x[3]), float(x[4])))
    return clean[-total_bars:]

# ==============================================================================
# 2. INDIKATOR KUANTITATIF (IDENTIK 1:1 DENGAN APEX DEDICATED V5)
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

def adx_series(h, l, c, period=14):
    n = len(c)
    tr_s, pdm_s, mdm_s = [0.0], [0.0], [0.0]
    for i in range(1, n):
        up, dn = h[i] - h[i - 1], l[i - 1] - l[i]
        pdm_s.append(up if (up > dn and up > 0) else 0.0)
        mdm_s.append(dn if (dn > up and dn > 0) else 0.0)
        tr_s.append(max(h[i] - l[i], abs(h[i] - c[i - 1]), abs(l[i] - c[i - 1])))
    sm_tr, sm_p, sm_m = wilder_rma(tr_s, period), wilder_rma(pdm_s, period), wilder_rma(mdm_s, period)
    dx = [0.0] * n
    for i in range(n):
        tv = sm_tr[i]
        if tv is None or tv <= 1e-12:
            continue
        pdi, mdi = 100.0 * sm_p[i] / tv, 100.0 * sm_m[i] / tv
        den = pdi + mdi
        dx[i] = (100.0 * abs(pdi - mdi) / den) if den > 1e-12 else 0.0
    return wilder_rma(dx, period)

def supertrend_series(h, l, c, period=10, mult=3.0):
    n = len(c)
    atr = atr_series(h, l, c, period)
    st_dir, st_val = [0] * n, [None] * n
    upper, lower = [0.0] * n, [0.0] * n
    for i in range(period, n):
        if atr[i] is None:
            continue
        hl2 = (h[i] + l[i]) / 2.0
        bu, bl = hl2 + mult * atr[i], hl2 - mult * atr[i]
        if i == period or st_val[i - 1] is None:
            upper[i], lower[i] = bu, bl
            st_dir[i] = 1 if c[i] >= hl2 else -1
            st_val[i] = lower[i] if st_dir[i] == 1 else upper[i]
            continue
        upper[i] = bu if (bu < upper[i - 1] or c[i - 1] > upper[i - 1]) else upper[i - 1]
        lower[i] = bl if (bl > lower[i - 1] or c[i - 1] < lower[i - 1]) else lower[i - 1]
        st_dir[i] = (-1 if c[i] < lower[i] else 1) if st_dir[i - 1] == 1 else (1 if c[i] > upper[i] else -1)
        st_val[i] = lower[i] if st_dir[i] == 1 else upper[i]
    return st_dir, st_val

def precompute_coin(bars):
    t = [b[0] for b in bars]
    o = [b[1] for b in bars]
    h = [b[2] for b in bars]
    l = [b[3] for b in bars]
    c = [b[4] for b in bars]
    n = len(bars)

    ema200_1h = ema_series(c, 200)
    atr14 = atr_series(h, l, c, 14)
    adx14 = adx_series(h, l, c, 14)
    st_dir, st_val = supertrend_series(h, l, c, 10, 3.0)

    # Bangun candle 4H tertutup dari data 1H (tanpa look-ahead bias)
    c4_closes = []
    c4_last = [None] * n
    ema200_4h_aligned = [None] * n
    ema4_val = None
    k4 = 2.0 / 201.0

    for i in range(n):
        # Candle 4H tutup setiap kelipatan 4 jam UTC (03:00, 07:00, 11:00, dst.)
        hour_utc = (t[i] // 3600000) % 24
        if hour_utc % 4 == 3:
            c4_closes.append(c[i])
            if len(c4_closes) == 200:
                ema4_val = sum(c4_closes) / 200.0
            elif len(c4_closes) > 200 and ema4_val is not None:
                ema4_val = c[i] * k4 + ema4_val * (1.0 - k4)
        c4_last[i] = c4_closes[-1] if c4_closes else None
        ema200_4h_aligned[i] = ema4_val

    # Hitung skor Quant (ADX * ER / CHOP * 100)
    quant = [0.0] * n
    for i in range(14, n):
        tr_sum = sum(max(h[k] - l[k], abs(h[k] - c[k - 1]), abs(l[k] - c[k - 1])) for k in range(i - 13, i + 1))
        rng = max(h[i - 13:i + 1]) - min(l[i - 13:i + 1])
        chop = 100.0 if (rng <= 1e-12 or tr_sum <= 0) else (100.0 * math.log10(tr_sum / rng) / math.log10(14))
        direction = abs(c[i] - c[i - 10])
        vol = sum(abs(c[k] - c[k - 1]) for k in range(i - 9, i + 1))
        er = (direction / vol) if vol > 1e-12 else 0.0
        adx_v = adx14[i] if adx14[i] is not None else 0.0
        quant[i] = (adx_v * er) / max(chop, 1.0) * 100.0

    return {
        "t": t, "o": o, "h": h, "l": l, "c": c,
        "ema200_1h": ema200_1h, "ema200_4h": ema200_4h_aligned, "c4": c4_last,
        "atr": atr14, "st_dir": st_dir, "st_val": st_val, "quant": quant
    }

# ==============================================================================
# 3. ENGINE SIMULASI BACKTEST PURE ST-1H
# ==============================================================================
def run_backtest(data_map, days, slot_mode="1_SLOT"):
    # Sinkronkan indeks waktu berdasarkan koin pertama
    ref_sym = TOP7_COINS[0]
    ref_t = data_map[ref_sym]["t"]
    end_idx = len(ref_t) - 1
    start_idx = max(850, end_idx - (days * 24))

    # Petakan timestamp -> index per koin
    ts_idx = {sym: {ts: idx for idx, ts in enumerate(d["t"])} for sym, d in data_map.items()}

    equity = INITIAL_CAPITAL
    peak = INITIAL_CAPITAL
    max_dd = 0.0
    positions = {}  # sym -> dict
    trades = []
    cur_sl_streak = 0
    max_sl_streak = 0

    for step in range(start_idx, end_idx):
        ts = ref_t[step]

        # 1. Cek Exit (SL Intrabar & Flip Supertrend 1H pada Closed Candle)
        closed_syms = []
        for sym, pos in positions.items():
            idx = ts_idx[sym].get(ts)
            if idx is None:
                continue
            d = data_map[sym]
            hi, lo, cl = d["h"][idx], d["l"][idx], d["c"][idx]
            exit_px = None

            if pos["dir"] == "LONG":
                if lo <= pos["sl"]:
                    exit_px = pos["sl"]
                elif d["st_dir"][idx] == -1:
                    exit_px = cl
            else:
                if hi >= pos["sl"]:
                    exit_px = pos["sl"]
                elif d["st_dir"][idx] == 1:
                    exit_px = cl

            if exit_px is not None:
                raw_ret = ((exit_px - pos["entry"]) / pos["entry"]) if pos["dir"] == "LONG" else ((pos["entry"] - exit_px) / pos["entry"])
                pnl = pos["notional"] * (raw_ret - 2.0 * FEE_SLIP_PER_SIDE)
                equity += pnl
                trades.append(pnl)
                if pnl < 0:
                    cur_sl_streak += 1
                    max_sl_streak = max(max_sl_streak, cur_sl_streak)
                else:
                    cur_sl_streak = 0
                closed_syms.append(sym)

        for sym in closed_syms:
            del positions[sym]

        if equity > peak:
            peak = equity
        dd = (peak - equity) / peak if peak > 0 else 0.0
        max_dd = max(max_dd, dd)
        dd_mult = 0.5 if dd >= DD_BRAKE_PCT else 1.0

        # 2. Tentukan Kapasitas Slot
        if slot_mode == "1_SLOT":
            max_slots = 1
        else:
            max_slots = 3 if equity >= SLOT_3_THRESHOLD else 2

        if len(positions) >= max_slots or equity < 2.0:
            continue

        # 3. Scan Kandidat ST-1H Aligned 4H (Closed Candle)
        cands = []
        for sym in TOP7_COINS:
            if sym in positions:
                continue
            idx = ts_idx[sym].get(ts)
            if idx is None or idx < 2:
                continue
            d = data_map[sym]
            e1, e4, c4, atr, stv = d["ema200_1h"][idx], d["ema200_4h"][idx], d["c4"][idx], d["atr"][idx], d["st_val"][idx]
            if any(x is None for x in (e1, e4, c4, atr, stv)):
                continue

            cl = d["c"][idx]
            st_now, st_prev = d["st_dir"][idx], d["st_dir"][idx - 1]
            direction = None
            if st_now == 1 and st_prev == -1 and cl > e1 and c4 > e4:
                direction = "LONG"
            elif st_now == -1 and st_prev == 1 and cl < e1 and c4 < e4:
                direction = "SHORT"

            if direction:
                sl_dist = max(abs(cl - stv), atr * 1.5, cl * 0.01)
                cands.append({"sym": sym, "dir": direction, "px": cl, "sl_dist": sl_dist, "quant": d["quant"][idx]})

        # 4. Eksekusi Prioritas Full Quant
        cands.sort(key=lambda x: -x["quant"])
        for c in cands:
            if len(positions) >= max_slots:
                break
            margin_per_slot = (equity / float(max_slots)) * 0.95
            max_notional = margin_per_slot * float(LEVERAGE)
            if max_notional < MIN_ORDER_USD:
                continue
            liq_dist = c["px"] * (0.85 / float(LEVERAGE))
            eff_sl = min(c["sl_dist"], liq_dist)
            target_notional = (equity * RISK_M2_ST * dd_mult) / max(eff_sl / c["px"], 0.005)
            notional = max(MIN_ORDER_USD, min(target_notional, max_notional))
            sl_px = (c["px"] - eff_sl) if c["dir"] == "LONG" else (c["px"] + eff_sl)
            positions[c["sym"]] = {"dir": c["dir"], "entry": c["px"], "sl": sl_px, "notional": notional}

    wins = [x for x in trades if x > 0]
    losses = [x for x in trades if x < 0]
    tot = len(trades)
    wr = (len(wins) / tot * 100.0) if tot > 0 else 0.0
    pf = (sum(wins) / abs(sum(losses))) if losses else (99.0 if wins else 0.0)
    growth = ((equity - INITIAL_CAPITAL) / INITIAL_CAPITAL) * 100.0
    return {"eq": equity, "growth": growth, "trades": tot, "wr": wr, "pf": pf, "max_sl": max_sl_streak, "max_dd": max_dd * 100.0}

# ==============================================================================
# 4. JALANKAN KOMPARASI
# ==============================================================================
if __name__ == "__main__":
    print("⏳ Menarik data historis 1H Top 7 Koin dari Bybit (±360 hari)...")
    data_map = {}
    for sym in TOP7_COINS:
        bars = fetch_klines_1h(sym, total_bars=9600)
        data_map[sym] = precompute_coin(bars)
        print(f"   ✅ {sym}: {len(bars)} candle 1H siap")

    for mode, label in [("1_SLOT", "Pure ST-1H (1 Slot — Porsi Asli M2)"), ("FULL_SLOT", "Pure ST-1H (Full Slot: 2 -> 3 @ $30)")]:
        print(f"\n📊 {label}")
        print("| Periode | Saldo Akhir | Growth | Total Trade | Win Rate | Profit Factor | Max SL | Max DD |")
        print("| :--- | :---: | :---: | :---: | :---: | :---: | :---: | :---: |")
        for d in [90, 180, 270, 360]:
            r = run_backtest(data_map, d, slot_mode=mode)
            print(f"| {d} Hari | ${r['eq']:.2f} | {r['growth']:+.1f}% | {r['trades']} | {r['wr']:.1f}% | {r['pf']:.2f} | {r['max_sl']}x | -{r['max_dd']:.1f}% |")
