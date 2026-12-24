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
# BACKTEST "TEORI KEHAMPAAN V3" — DETEKTOR LEDAKAN BERITA (TANPA JEDA JAM KAKU)
# ==============================================================================
# Perbaikan dari V2:
#   1. Hapus Jeda Jam Kaku (0H Global, 0H Per-Koin):
#      Diganti "Price Reset" — setelah selesai trade, koin cukup menunggu harga
#      kembali menyentuh EMA 28 (gelombang lama hampa) agar tidak melewatkan
#      ledakan berita baru meski hanya berselang beberapa jam.
#   2. Detektor Ledakan Berita (Extreme Anomaly) & 2-Candle Searah:
#      - Mode 1-Candle Marubozu: Vol >= 3.0x/4.0x SMA20, Body >= 1.8/2.0 ATR,
#        wick berlawanan <= 15% (dominasi penuh satu arah).
#      - Mode 2-Candle (Long-Long / Short-Short): 2 candle 15m berturut-turut
#        searah, masing-masing Body >= 0.8 ATR, Vol >= 2.5x SMA20, di luar BB.
#   3. TP Realitas Pasar (Parabolik + 1-Cdl berlawanan, atau Close tembus EMA14).
#   4. SL Rapat Struktur (1-Candle 0.20 ATR vs 2-Candle 0.35 ATR) + Fee 0.15%.
# ==============================================================================

BYBIT_BASE = os.getenv("BYBIT_API_BASE", "https://api.bybit.com").rstrip("/")
RELAY_SECRET = os.getenv("RELAY_SECRET", "").strip()
TEST_DAYS = int(os.getenv("KEHAMPAAN_DAYS", "90"))
MC_RUNS = int(os.getenv("MC_RUNS", "1000"))

INIT_CAP = 14.50
LEVERAGE = 10
RISK_PCT = 0.03
MIN_ORDER_USD = 5.0
FEE_PER_SIDE = 0.00055      # Taker fee Bybit 0.055%
SLIPPAGE_PER_SIDE = 0.0002  # Estimasi slippage market order 15m (0.02%)

MID_COINS_7 = ["NEARUSDT", "ETHUSDT", "SUIUSDT", "XRPUSDT", "BNBUSDT", "LINKUSDT", "AVAXUSDT"]
EXCLUDE_STABLE = set(MID_COINS_7 + ["BTCUSDT", "USDCUSDT", "USDEUSDT", "FDUSDUSDT", "TUSDUSDT"])

SCENARIOS = [
    {"id": "N1", "label": "N1. News Spike (1-Cdl | Vol>=3x | Body>=1.8ATR | SL 1C)",      "mode": "1C_NEWS", "vol_m": 3.0, "body_m": 1.8, "sl_mode": "1C", "sl_atr": 0.20},
    {"id": "N2", "label": "N2. Extreme News (1-Cdl | Vol>=4x | Body>=2.0ATR | SL 1C)",    "mode": "1C_NEWS", "vol_m": 4.0, "body_m": 2.0, "sl_mode": "1C", "sl_atr": 0.20},
    {"id": "N3", "label": "N3. Long-Long/Short-Short (2-Cdl | Vol>=2.5x | SL 1C)",        "mode": "2C_TREND","vol_m": 2.5, "body_m": 0.8, "sl_mode": "1C", "sl_atr": 0.20},
    {"id": "N4", "label": "N4. Long-Long/Short-Short Anti-Wick (2-Cdl | Vol>=2.5x | 2C)", "mode": "2C_TREND","vol_m": 2.5, "body_m": 0.8, "sl_mode": "2C", "sl_atr": 0.35},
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
    h = {"Accept": "application/json", "User-Agent": "ApexKehampaanV3/1.0"}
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


# ==============================================================================
# 1. DYNAMIC SCREENER: 12 ALTCOIN HIGH-MOMENTUM LIKUID BYBIT
# ==============================================================================
def screen_high_momentum_altcoins(top_n=12):
    res = api_get("/v5/market/tickers", {"category": "linear"})
    cands = []
    for t in res.get("list", []):
        sym = t.get("symbol", "")
        if not sym.endswith("USDT") or sym in EXCLUDE_STABLE or sym.startswith("1000000"):
            continue
        turnover = float(t.get("turnover24h") or 0.0)
        last = float(t.get("lastPrice") or 0.0)
        hi24 = float(t.get("highPrice24h") or 0.0)
        lo24 = float(t.get("lowPrice24h") or 0.0)
        chg24 = abs(float(t.get("price24hPcnt") or 0.0))
        if turnover < 15_000_000 or last <= 0 or lo24 <= 0:
            continue
        range_pct = (hi24 - lo24) / lo24
        score = (range_pct * 0.6 + chg24 * 0.4) * math.log10(max(turnover, 10.0))
        cands.append((score, sym, chg24 * 100.0, range_pct * 100.0, turnover / 1e6))

    cands.sort(key=lambda x: -x[0])
    picked = [x[1] for x in cands[:top_n]]
    print(f"🔎 Screener Top {len(picked)} High-Momentum Altcoins (Turnover >= $15M):")
    for sc, sym, chg, rng, to_m in cands[:top_n]:
        print(f"   - {sym:12s} | |24H|: {chg:5.1f}% | Range: {rng:5.1f}% | Vol24H: ${to_m:6.1f}M")
    return picked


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
                "max_lev": int(float(lev.get("maxLeverage", 20) or 20)),
            }
    return specs


def fetch_klines_15m(symbol, start_ms, end_ms):
    all_rows = {}
    cur_end = end_ms
    step_ms = 15 * 60 * 1000
    for _ in range(15):
        res = api_get("/v5/market/kline", {
            "category": "linear", "symbol": symbol,
            "interval": "15", "limit": 1000, "end": cur_end
        })
        raw = res.get("list", [])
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
        time.sleep(0.04)

    rows = [all_rows[k] for k in sorted(all_rows.keys())]
    if len(rows) < 300:
        return None
    return {
        "t": [x[0] for x in rows], "o": [x[1] for x in rows],
        "h": [x[2] for x in rows], "l": [x[3] for x in rows],
        "c": [x[4] for x in rows], "v": [x[5] for x in rows],
    }


# ==============================================================================
# 2. INDIKATOR 15M (EMA 7/14/28, ATR 14, BB 20, SMA VOL 20)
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


def atr_series(h, l, c, period=14):
    n = len(c)
    if n < period:
        return [None] * n
    tr = [h[0] - l[0]]
    for i in range(1, n):
        tr.append(max(h[i] - l[i], abs(h[i] - c[i - 1]), abs(l[i] - c[i - 1])))
    out = [None] * (period - 1)
    rma = sum(tr[:period]) / float(period)
    out.append(rma)
    for v in tr[period:]:
        rma = ((rma * (period - 1)) + v) / float(period)
        out.append(rma)
    return out


def precompute_15m(kl):
    t, o, h, l, c, v = kl["t"], kl["o"], kl["h"], kl["l"], kl["c"], kl["v"]
    n = len(c)
    e7 = ema_series(c, 7)
    e14 = ema_series(c, 14)
    e28 = ema_series(c, 28)
    atr = atr_series(h, l, c, 14)

    up_bb, lo_bb, vol_ma = [None] * n, [None] * n, [None] * n
    for i in range(19, n):
        wc = c[i - 19:i + 1]
        m = sum(wc) / 20.0
        sd = math.sqrt(sum((x - m) ** 2 for x in wc) / 20.0)
        up_bb[i] = m + 2.0 * sd
        lo_bb[i] = m - 2.0 * sd
        vol_ma[i] = sum(v[i - 19:i + 1]) / 20.0

    return {
        "t": t, "o": o, "h": h, "l": l, "c": c, "v": v,
        "t_idx": {ts: idx for idx, ts in enumerate(t)},
        "e7": e7, "e14": e14, "e28": e28, "atr": atr,
        "up_bb": up_bb, "lo_bb": lo_bb, "vol_ma": vol_ma,
    }


# ==============================================================================
# 3. SIMULATOR V3 (PRICE RESET EMA28 + DETEKTOR LEDAKAN BERITA / 2-CANDLE)
# ==============================================================================
def run_sim_v3(data_map, coin_pool, specs, all_ts, start_ms, end_ms, sc):
    lo_i = bisect.bisect_left(all_ts, start_ms)
    hi_i = bisect.bisect_right(all_ts, end_ms)
    window_ts = all_ts[lo_i:hi_i]

    eq, peak, max_dd = INIT_CAP, INIT_CAP, 0.0
    open_pos = {}
    need_reset = {}

    trades = []
    ret_fracs = []
    total_fee_usd = 0.0
    sl_count, tp_count = 0, 0

    mode = sc["mode"]
    vol_m = sc["vol_m"]
    body_m = sc["body_m"]
    sl_mode = sc["sl_mode"]
    sl_atr = sc["sl_atr"]

    for ts in window_ts:
        # 0. UPDATE STATUS PRICE RESET (SENTUH EMA 28 = GELOMBANG LAMA SELESAI)
        for sym in list(need_reset.keys()):
            if not need_reset[sym]:
                continue
            d = data_map.get(sym)
            if not d:
                continue
            i = d["t_idx"].get(ts)
            if i is None:
                continue
            e28 = d["e28"][i]
            if e28 is not None and d["l"][i] <= e28 <= d["h"][i]:
                need_reset[sym] = False

        # 1. KELOLA POSISI AKTIF
        for sym in list(open_pos.keys()):
            d = data_map[sym]
            i = d["t_idx"].get(ts)
            if i is None:
                continue
            pos = open_pos[sym]
            is_long = pos["dir"] == "LONG"
            o, h, l, c = d["o"][i], d["h"][i], d["l"][i], d["c"][i]
            e7, e14, atr = d["e7"][i], d["e14"][i], d["atr"][i]

            closed_px = None
            hit_sl = (l <= pos["sl"]) if is_long else (h >= pos["sl"])
            if hit_sl:
                closed_px = pos["sl"]
            elif e7 is not None and e14 is not None and atr is not None:
                parabolic = (abs(c - e7) >= 1.5 * atr)
                opp_candle = (c < o) if is_long else (c > o)
                hit_ema14 = (c <= e14) if is_long else (c >= e14)
                if (parabolic and opp_candle) or hit_ema14:
                    closed_px = c

            if closed_px is not None:
                gross_pct = ((closed_px - pos["entry"]) / pos["entry"]) if is_long else ((pos["entry"] - closed_px) / pos["entry"])
                cost_pct = 2.0 * (FEE_PER_SIDE + SLIPPAGE_PER_SIDE)
                pnl_usd = max(-(pos["notional"] / pos["lev"]), pos["notional"] * (gross_pct - cost_pct))
                total_fee_usd += pos["notional"] * cost_pct
                eq_before = max(0.01, eq)
                eq = max(0.01, eq + pnl_usd)
                peak = max(peak, eq)
                max_dd = max(max_dd, (peak - eq) / peak * 100.0)
                ret_fracs.append(max(-0.95, pnl_usd / eq_before))
                trades.append(pnl_usd)
                if pnl_usd > 0:
                    tp_count += 1
                else:
                    sl_count += 1
                need_reset[sym] = True
                del open_pos[sym]

        # 2. KAPASITAS SLOT (Tanpa jeda jam global!)
        max_slots = 3 if eq >= 50.0 else 2
        if eq < 2.0 or len(open_pos) >= max_slots:
            continue

        # 3. SCAN LEDAKAN BERITA / 2-CANDLE SEARAH
        cands = []
        for sym in coin_pool:
            if sym not in data_map or sym in open_pos or need_reset.get(sym, False):
                continue
            d = data_map[sym]
            i = d["t_idx"].get(ts)
            if i is None or i < 30:
                continue

            o, h, l, c, v = d["o"][i], d["h"][i], d["l"][i], d["c"][i], d["v"][i]
            e7, e14, e28, atr = d["e7"][i], d["e14"][i], d["e28"][i], d["atr"][i]
            up_bb, lo_bb, vma = d["up_bb"][i], d["lo_bb"][i], d["vol_ma"][i]
            if any(x is None for x in (e7, e14, e28, atr, up_bb, lo_bb, vma)) or atr <= 1e-12 or vma <= 0:
                continue

            rng = max(h - l, 1e-12)
            body = abs(c - o)
            direction = None

            if mode == "1C_NEWS":
                if body < body_m * atr or v < vol_m * vma or abs(c - e7) > 4.0 * atr:
                    continue
                if e7 > e14 > e28 and c > o and c > up_bb and ((h - c) / rng <= 0.15):
                    direction = "LONG"
                elif e7 < e14 < e28 and c < o and c < lo_bb and ((c - l) / rng <= 0.15):
                    direction = "SHORT"

            elif mode == "2C_TREND":
                po, ph, pl, pc = d["o"][i - 1], d["h"][i - 1], d["l"][i - 1], d["c"][i - 1]
                pbody = abs(pc - po)
                if body < body_m * atr or pbody < body_m * atr or v < vol_m * vma or abs(c - e7) > 4.0 * atr:
                    continue
                if e7 > e14 > e28 and c > o and pc > po and c > pc and c > up_bb and ((h - c) / rng <= 0.20):
                    direction = "LONG"
                elif e7 < e14 < e28 and c < o and pc < po and c < pc and c < lo_bb and ((c - l) / rng <= 0.20):
                    direction = "SHORT"

            if direction:
                score = (body / atr) * (v / vma)
                cands.append((score, sym, i, direction))

        cands.sort(key=lambda x: -x[0])
        for score, sym, i, direction in cands:
            if len(open_pos) >= max_slots:
                break
            d = data_map[sym]
            h, l, c, atr = d["h"][i], d["l"][i], d["c"][i], d["atr"][i]
            if sl_mode == "1C":
                sl_px = (l - sl_atr * atr) if direction == "LONG" else (h + sl_atr * atr)
            else:
                low2, hi2 = min(l, d["l"][i - 1]), max(h, d["h"][i - 1])
                sl_px = (low2 - sl_atr * atr) if direction == "LONG" else (hi2 + sl_atr * atr)

            sl_dist = abs(c - sl_px)
            if sl_dist <= c * 0.002:
                continue

            sp = specs.get(sym, {"min_qty": 0.0, "min_notional": MIN_ORDER_USD, "max_lev": 20})
            eff_lev = min(LEVERAGE, sp["max_lev"])
            coin_min = max(sp["min_notional"], sp["min_qty"] * c)
            max_notional = (eq / float(max_slots)) * 0.95 * float(eff_lev)
            if max_notional < coin_min:
                continue

            target_notional = (eq * RISK_PCT) / max(sl_dist / c, 0.004)
            notional = max(coin_min, min(target_notional, max_notional))
            open_pos[sym] = {
                "dir": direction, "entry": c, "sl": sl_px,
                "notional": notional, "lev": eff_lev,
            }

    tot = len(trades)
    wr = (tp_count / tot * 100.0) if tot > 0 else 0.0
    wins = [x for x in trades if x > 0]
    losses = [x for x in trades if x <= 0]
    gw, gl = sum(wins), abs(sum(losses))
    pf = (gw / gl) if gl > 0 else (99.0 if gw > 0 else 0.0)
    avg_w = (gw / len(wins)) if wins else 0.0
    avg_l = (gl / len(losses)) if losses else 0.0
    growth = (eq - INIT_CAP) / INIT_CAP * 100.0
    days_span = max(1.0, (end_ms - start_ms) / 86_400_000.0)

    return {
        "tot": tot, "trd_day": tot / days_span, "wr": wr, "pf": pf,
        "avg_w": avg_w, "avg_l": avg_l, "fee": total_fee_usd,
        "max_dd": max_dd, "eq": eq, "growth": growth, "ret_fracs": ret_fracs,
    }


def run_mc(ret_fracs, n_runs=1000, seed=42):
    if not ret_fracs:
        return {"prob": 0.0, "med": 0.0, "dd95": 0.0}
    rng = random.Random(seed)
    gs, dds = [], []
    n = len(ret_fracs)
    for _ in range(n_runs):
        seq = rng.choices(ret_fracs, k=n)
        eq, pk, mdd = INIT_CAP, INIT_CAP, 0.0
        for r in seq:
            eq = max(0.01, eq * (1.0 + r))
            if eq > pk:
                pk = eq
            dd = (pk - eq) / pk * 100.0
            if dd > mdd:
                mdd = dd
        gs.append((eq - INIT_CAP) / INIT_CAP * 100.0)
        dds.append(mdd)
    gs.sort()
    dds.sort()
    return {
        "prob": sum(1 for g in gs if g > 0) / float(n_runs) * 100.0,
        "med": percentile(gs, 50),
        "dd95": percentile(dds, 95),
    }


def eval_group(title, coin_pool, data_map, specs, all_ts, start_ms, end_ms):
    day_ms = 86_400_000
    n_m = max(1, int((end_ms - start_ms) // (30 * day_ms)))
    out = [
        f"### {title}",
        "| Skenario V3 (15m • Tanpa Jeda Jam) | Trd (Trd/Hr) | WR | PF | Avg Win / Loss | Total Fee | Max DD | WF 30H | MC Prob / Med / DD95 | Saldo Akhir (Growth) |",
        "| :--- | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :---: |",
    ]
    for sc in SCENARIOS:
        r = run_sim_v3(data_map, coin_pool, specs, all_ts, start_ms, end_ms, sc)
        wf_g = []
        for m in range(n_m):
            ms = start_ms + m * 30 * day_ms
            me = min(end_ms, ms + 30 * day_ms)
            wf_g.append(run_sim_v3(data_map, coin_pool, specs, all_ts, ms, me, sc)["growth"])
        wf_pos = sum(1 for g in wf_g if g > 0)
        mc = run_mc(r["ret_fracs"], n_runs=MC_RUNS)
        out.append(
            f"| **{sc['label']}** | {r['tot']} (`{r['trd_day']:.2f}`) | {r['wr']:.1f}% | **{r['pf']:.2f}** | "
            f"`+${r['avg_w']:.2f} / -${r['avg_l']:.2f}` | `${r['fee']:.2f}` | -{r['max_dd']:.1f}% | "
            f"`{wf_pos}/{n_m}` | `{mc['prob']:.1f}%` / `{mc['med']:+.1f}%` / `-{mc['dd95']:.1f}%` | "
            f"**${r['eq']:.2f} ({r['growth']:+.1f}%)** |"
        )
    return out


def main():
    end_ms = int(time.time() * 1000)
    start_ms = end_ms - TEST_DAYS * 86_400_000
    print(f"🧪 BACKTEST TEORI KEHAMPAAN V3 — DETEKTOR BERITA & 2-CANDLE (15m | {TEST_DAYS} Hari)...")

    hot_coins = screen_high_momentum_altcoins(top_n=12)
    all_coins = sorted(set(hot_coins + MID_COINS_7))
    specs = fetch_specs(all_coins)

    data_map = {}
    for sym in all_coins:
        print(f"  ⬇️ Fetch 15m {sym}...")
        kl = fetch_klines_15m(sym, start_ms - 50 * 900_000, end_ms)
        if kl:
            data_map[sym] = precompute_15m(kl)

    hot_valid = [s for s in hot_coins if s in data_map]
    mid_valid = [s for s in MID_COINS_7 if s in data_map]
    all_ts = sorted({ts for s in data_map for ts in data_map[s]["t"] if ts >= start_ms})
    if not all_ts:
        raise SystemExit("❌ Gagal mengambil data 15m Bybit.")

    a_start, a_end = all_ts[0], all_ts[-1]
    lines = [
        "## 🧪 HASIL BACKTEST TEORI KEHAMPAAN V3 (NEWS SPIKE & 2-CANDLE • TANPA JEDA JAM)",
        f"- **Rentang Data:** `{fmt_date(a_start)}` s/d `{fmt_date(a_end)}` (`{TEST_DAYS}` Hari) | **Modal:** `${INIT_CAP:.2f}` | **Lev:** `{LEVERAGE}x` | **Biaya:** `0.15%`",
        f"- **Pool Screener Altcoin ({len(hot_valid)}):** `{', '.join(hot_valid)}`",
        f"- **Pool Mid-Coin ({len(mid_valid)}):** `{', '.join(mid_valid)}`",
        "", "---",
    ]
    lines += eval_group("1. GRUP A — Screened High-Momentum Altcoins", hot_valid, data_map, specs, all_ts, a_start, a_end)
    lines += ["", "---"]
    lines += eval_group("2. GRUP B — Pembanding Top 7 Mid-Coin Standar", mid_valid, data_map, specs, all_ts, a_start, a_end)

    report = "\n".join(lines)
    print("\n" + report)
    summary_path = os.getenv("GITHUB_STEP_SUMMARY", "").strip()
    if summary_path:
        with open(summary_path, "a", encoding="utf-8") as f:
            f.write(report + "\n")


if __name__ == "__main__":
    main()
