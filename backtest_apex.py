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
# BACKTEST "SWEET SPOT TRAP BREAKOUT" (SQUEEZE + BUILD-UP + STOP-MARKET 1H)
# ==============================================================================
# 4 Metode Validasi Penuh (720 Hari / 2 Tahun):
#   1. OOS vs IS      : Thn 1 OOS vs Thn 2 IS vs Full 2Thn
#   2. Walk-Forward   : Per Kuartal (90 Hari)
#   3. Rolling 12 Bln : 12 Titik Start x 360 Hari (Pos / Med / WorstDD)
#   4. Monte Carlo    : 2.000x (Order Shuffle + Bootstrap 1Thn + P5 + DD>=50%)
#
# Keunggulan Entry Tidak Lambat:
#   - Order jebakan (Buy Stop / Sell Stop) ditanam di awal candle 1H berdasarkan
#     Donchian(20) + Buffer ATR dari candle tertutup sebelumnya (Zero Look-Ahead).
#   - Begitu harga intraday (High/Low) menyentuh trigger, order langsung aktif
#     di awal ledakan TANPA menunggu candle 1H selesai!
# ==============================================================================

BYBIT_BASE = os.getenv("BYBIT_API_BASE", "https://api.bybit.com").rstrip("/")
RELAY_SECRET = os.getenv("RELAY_SECRET", "").strip()
TEST_DAYS = int(os.getenv("TRAP_DAYS", "720"))
MC_RUNS = int(os.getenv("MC_RUNS", "2000"))

INIT_CAP = 14.50
LEVERAGE = 10
RISK_PCT = 0.03
MIN_ORDER_USD = 5.0
FEE_PER_SIDE = 0.00055      # Taker fee Bybit 0.055%
SLIPPAGE_PER_SIDE = 0.00025 # Slippage Stop-Market saat breakout (0.025%)

# Grup B: 8 Koin Utama (Top 7 + BTC)
CORE_8_COINS = ["BTCUSDT", "NEARUSDT", "ETHUSDT", "SUIUSDT", "XRPUSDT", "BNBUSDT", "LINKUSDT", "AVAXUSDT"]
# Pool kandidat Altcoin volatil lama (punya histori penuh 2 tahun di Bybit)
ALT_POOL_2Y = [
    "SOLUSDT", "DOGEUSDT", "PEPEUSDT", "WIFUSDT", "ORDIUSDT", "TIAUSDT",
    "INJUSDT", "FETUSDT", "OPUSDT", "ARBUSDT", "SEIUSDT", "APTUSDT",
    "RNDRUSDT", "STXUSDT", "GALAUSDT", "RUNEUSDT", "FTMUSDT", "IMXUSDT"
]

SCENARIOS = [
    {"id": "T1", "label": "T1. Sweet Spot Murni (Squeeze+BuildUp | Buf 0.35ATR | Trail EMA20)", "buf": 0.35, "buildup": True,  "exit_mode": "EMA20"},
    {"id": "T2", "label": "T2. Sweet Spot ST-1H (Squeeze+BuildUp | Buf 0.35ATR | Trail ST1H)",  "buf": 0.35, "buildup": True,  "exit_mode": "ST1H"},
    {"id": "T3", "label": "T3. Fast Trap (Squeeze Only | Buf 0.25ATR | Trail EMA20)",           "buf": 0.25, "buildup": False, "exit_mode": "EMA20"},
    {"id": "T4", "label": "T4. Fast Trap ST-1H (Squeeze Only | Buf 0.25ATR | Trail ST1H)",      "buf": 0.25, "buildup": False, "exit_mode": "ST1H"},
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
    h = {"Accept": "application/json", "User-Agent": "ApexTrapBreakout2Y/1.0"}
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


def screen_altcoins_2y(top_n=10):
    """Pilih Top N altcoin paling volatil & likuid dari pool altcoin berusia >= 2 tahun."""
    res = api_get("/v5/market/tickers", {"category": "linear"})
    pool_set = set(ALT_POOL_2Y)
    cands = []
    for t in res.get("list", []):
        sym = t.get("symbol", "")
        if sym not in pool_set:
            continue
        turnover = float(t.get("turnover24h") or 0.0)
        hi24 = float(t.get("highPrice24h") or 0.0)
        lo24 = float(t.get("lowPrice24h") or 0.0)
        chg24 = abs(float(t.get("price24hPcnt") or 0.0))
        if turnover < 10_000_000 or lo24 <= 0:
            continue
        rng = (hi24 - lo24) / lo24
        score = (rng * 0.6 + chg24 * 0.4) * math.log10(max(turnover, 10.0))
        cands.append((score, sym))
    cands.sort(key=lambda x: -x[0])
    picked = [x[1] for x in cands[:top_n]]
    if len(picked) < top_n:
        for s in ALT_POOL_2Y:
            if s not in picked:
                picked.append(s)
            if len(picked) >= top_n:
                break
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


def fetch_klines(symbol, interval, start_ms, end_ms):
    all_rows = {}
    cur_end = end_ms
    step_ms = int(interval) * 60 * 1000
    for _ in range(25):
        res = api_get("/v5/market/kline", {
            "category": "linear", "symbol": symbol,
            "interval": str(interval), "limit": 1000, "end": cur_end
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

    rows = [all_rows[k] for k in sorted(all_rows.keys())]
    if len(rows) < 500:
        return None
    return {
        "t": [x[0] for x in rows], "o": [x[1] for x in rows],
        "h": [x[2] for x in rows], "l": [x[3] for x in rows], "c": [x[4] for x in rows],
    }


# ==============================================================================
# INDIKATOR 1H & 4H (EMA, ATR, DONCHIAN 20, BB WIDTH SQUEEZE, SUPERTREND 1H)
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


def precompute_coin(k1, k4):
    t1, o1, h1, l1, c1 = k1["t"], k1["o"], k1["h"], k1["l"], k1["c"]
    n1 = len(c1)
    e20 = ema_series(c1, 20)
    atr = atr_series(h1, l1, c1, 14)
    st_dir, st_val = supertrend_series(h1, l1, c1, 10, 3.0)

    # EMA 200 4H dipetakan ke setiap candle 1H secara Zero Look-Ahead
    t4, c4 = k4["t"], k4["c"]
    e200_4 = ema_series(c4, 200)
    macro_dir = [0] * n1
    j4 = 0
    for i in range(n1):
        while j4 + 1 < len(t4) and t4[j4 + 1] + 14_400_000 <= t1[i] + 3_600_000:
            j4 += 1
        if e200_4[j4] is not None:
            macro_dir[i] = 1 if c4[j4] > e200_4[j4] else -1

    don_hi, don_lo, bb_w = [None] * n1, [None] * n1, [None] * n1
    squeeze_ok = [False] * n1
    for i in range(20, n1):
        don_hi[i] = max(h1[i - 20:i])
        don_lo[i] = min(l1[i - 20:i])
        wc = c1[i - 19:i + 1]
        m = sum(wc) / 20.0
        sd = math.sqrt(sum((x - m) ** 2 for x in wc) / 20.0)
        bb_w[i] = (4.0 * sd / m) if m > 1e-12 else 0.0

    for i in range(120, n1):
        hw = [bb_w[k] for k in range(i - 100, i) if bb_w[k] is not None]
        if len(hw) >= 50:
            hw.sort()
            p30 = percentile(hw, 30)
            if bb_w[i] is not None and bb_w[i] <= p30:
                squeeze_ok[i] = True

    return {
        "t": t1, "o": o1, "h": h1, "l": l1, "c": c1,
        "t_idx": {ts: idx for idx, ts in enumerate(t1)},
        "e20": e20, "atr": atr, "st_dir": st_dir, "st_val": st_val,
        "macro_dir": macro_dir, "don_hi": don_hi, "don_lo": don_lo,
        "squeeze_ok": squeeze_ok,
    }


# ==============================================================================
# SIMULATOR CONDITIONAL STOP-MARKET BREAKOUT (ZERO LOOK-AHEAD, INSTANT TRIGGER)
# ==============================================================================
def run_sim_trap(data_map, coin_pool, specs, all_ts, start_ms, end_ms, sc):
    lo_i = bisect.bisect_left(all_ts, start_ms)
    hi_i = bisect.bisect_right(all_ts, end_ms)
    window_ts = all_ts[lo_i:hi_i]

    eq, peak, max_dd = INIT_CAP, INIT_CAP, 0.0
    open_pos = {}
    trades, ret_fracs = [], []
    tp_cnt, sl_cnt = 0, 0
    buf_m = sc["buf"]
    req_buildup = sc["buildup"]
    exit_mode = sc["exit_mode"]

    for ts in window_ts:
        # 1. KELOLA POSISI AKTIF (Hard SL dicek dulu, baru Trailing Exit saat close 1H)
        for sym in list(open_pos.keys()):
            d = data_map[sym]
            i = d["t_idx"].get(ts)
            if i is None:
                continue
            pos = open_pos[sym]
            is_long = pos["dir"] == "LONG"
            h, l, c = d["h"][i], d["l"][i], d["c"][i]

            closed_px = None
            if (is_long and l <= pos["sl"]) or ((not is_long) and h >= pos["sl"]):
                closed_px = pos["sl"]
            else:
                if exit_mode == "EMA20" and d["e20"][i] is not None:
                    if (is_long and c < d["e20"][i]) or ((not is_long) and c > d["e20"][i]):
                        closed_px = c
                elif exit_mode == "ST1H":
                    if (is_long and d["st_dir"][i] == -1) or ((not is_long) and d["st_dir"][i] == 1):
                        closed_px = c

            if closed_px is not None:
                gross_pct = ((closed_px - pos["entry"]) / pos["entry"]) if is_long else ((pos["entry"] - closed_px) / pos["entry"])
                cost_pct = 2.0 * (FEE_PER_SIDE + SLIPPAGE_PER_SIDE)
                pnl_usd = max(-(pos["notional"] / pos["lev"]), pos["notional"] * (gross_pct - cost_pct))
                eq_before = max(0.01, eq)
                eq = max(0.01, eq + pnl_usd)
                peak = max(peak, eq)
                max_dd = max(max_dd, (peak - eq) / peak * 100.0)
                ret_fracs.append(max(-0.95, pnl_usd / eq_before))
                trades.append(pnl_usd)
                if pnl_usd > 0:
                    tp_cnt += 1
                else:
                    sl_cnt += 1
                del open_pos[sym]

        # 2. KAPASITAS SLOT S1 + TIERED DD BRAKE
        base_slots = 5 if eq >= 75 else (4 if eq >= 50 else (3 if eq >= 30 else 2))
        dd_now = (peak - eq) / peak if peak > 0 else 0.0
        risk_mult, allow_slots = 1.0, base_slots
        if dd_now >= 0.20:
            risk_mult, allow_slots = 0.35, 1
        elif dd_now >= 0.15:
            risk_mult, allow_slots = 0.50, 1
        elif dd_now >= 0.10:
            risk_mult = 0.70

        if eq < 2.0 or len(open_pos) >= allow_slots:
            continue

        # 3. SIMULASI ORDER JEBAKAN (STOP-MARKET) YG DIPASANG DARI CANDLE SEBELUMNYA (i-1)
        #    Jika harga intraday candle i (High/Low) menyentuh trigger -> INSTANT ENTRY!
        for sym in coin_pool:
            if len(open_pos) >= allow_slots:
                break
            if sym not in data_map or sym in open_pos:
                continue
            d = data_map[sym]
            i = d["t_idx"].get(ts)
            if i is None or i < 125:
                continue

            p = i - 1  # Semua syarat jebakan dihitung murni dari candle tertutup p = i - 1
            if not d["squeeze_ok"][p]:
                continue
            mdir = d["macro_dir"][p]
            R, S, atr = d["don_hi"][p], d["don_lo"][p], d["atr"][p]
            if mdir == 0 or R is None or S is None or atr is None or atr <= 1e-12:
                continue

            mid_box = (R + S) / 2.0
            direction = None
            trig_px = None

            if mdir == 1:
                if req_buildup:
                    if not (d["c"][p] > mid_box and d["c"][p - 1] > mid_box and d["c"][p - 2] > mid_box and (R - d["c"][p]) <= 1.2 * atr):
                        continue
                trig_px = R + buf_m * atr
                if d["o"][i] < trig_px <= d["h"][i]:
                    direction = "LONG"

            elif mdir == -1:
                if req_buildup:
                    if not (d["c"][p] < mid_box and d["c"][p - 1] < mid_box and d["c"][p - 2] < mid_box and (d["c"][p] - S) <= 1.2 * atr):
                        continue
                trig_px = S - buf_m * atr
                if d["l"][i] <= trig_px < d["o"][i]:
                    direction = "SHORT"

            if not direction:
                continue

            raw_sl = max(abs(trig_px - mid_box), 1.5 * atr)
            sp = specs.get(sym, {"min_qty": 0.0, "min_notional": MIN_ORDER_USD, "max_lev": 20})
            eff_lev = min(LEVERAGE, sp["max_lev"])
            sl_dist = min(raw_sl, trig_px * (0.80 / float(eff_lev)))
            sl_px = (trig_px - sl_dist) if direction == "LONG" else (trig_px + sl_dist)

            coin_min = max(sp["min_notional"], sp["min_qty"] * trig_px)
            max_notional = (eq / float(base_slots)) * 0.95 * float(eff_lev)
            if max_notional < coin_min:
                continue
            target_notional = (eq * RISK_PCT * risk_mult) / max(sl_dist / trig_px, 0.005)
            notional = max(coin_min, min(target_notional, max_notional))

            # Konservatif: cek apakah SL langsung tersentuh di candle yang sama setelah trigger
            if (direction == "LONG" and d["l"][i] <= sl_px) or (direction == "SHORT" and d["h"][i] >= sl_px):
                gross_pct = -sl_dist / trig_px
                cost_pct = 2.0 * (FEE_PER_SIDE + SLIPPAGE_PER_SIDE)
                pnl_usd = max(-(notional / eff_lev), notional * (gross_pct - cost_pct))
                eq_before = max(0.01, eq)
                eq = max(0.01, eq + pnl_usd)
                peak = max(peak, eq)
                max_dd = max(max_dd, (peak - eq) / peak * 100.0)
                ret_fracs.append(max(-0.95, pnl_usd / eq_before))
                trades.append(pnl_usd)
                sl_cnt += 1
            else:
                open_pos[sym] = {
                    "dir": direction, "entry": trig_px, "sl": sl_px,
                    "notional": notional, "lev": eff_lev,
                }

    tot = len(trades)
    wr = (tp_cnt / tot * 100.0) if tot > 0 else 0.0
    wins = [x for x in trades if x > 0]
    losses = [x for x in trades if x <= 0]
    gw, gl = sum(wins), abs(sum(losses))
    pf = (gw / gl) if gl > 0 else (99.0 if gw > 0 else 0.0)
    growth = (eq - INIT_CAP) / INIT_CAP * 100.0
    return {"tot": tot, "wr": wr, "pf": pf, "max_dd": max_dd, "eq": eq, "growth": growth, "ret_fracs": ret_fracs}


def run_mc_full(ret_fracs, n_runs=2000, seed=42):
    if not ret_fracs:
        return {"sh_dd95": 0.0, "sh_dd50": 0.0, "bt_prob": 0.0, "bt_p5": 0.0, "bt_med": 0.0}
    rng = random.Random(seed)
    n = len(ret_fracs)
    # 1. Order Shuffle (2 Tahun)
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

    # 2. Bootstrap 1 Tahun (setengah jumlah trade 2 tahun)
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


def evaluate_group_4_methods(title, coin_pool, data_map, specs, all_ts, a_start, a_end):
    day_ms = 86_400_000
    mid_ms = a_start + (a_end - a_start) // 2
    out = [
        f"### {title}",
        "| Skenario Trap (1H Stop-Market) | Thn 1 OOS | Thn 2 IS | Full 2Thn (Trd / WR / PF / DD) | WF 90H | Roll 12B (Pos / Med / WorstDD) | MC 2000x (Prob / P5 / Med / DD95 / DD>=50%) |",
        "| :--- | :---: | :---: | :---: | :---: | :---: | :---: |",
    ]
    for sc in SCENARIOS:
        r1 = run_sim_trap(data_map, coin_pool, specs, all_ts, a_start, mid_ms, sc)
        r2 = run_sim_trap(data_map, coin_pool, specs, all_ts, mid_ms, a_end, sc)
        rf = run_sim_trap(data_map, coin_pool, specs, all_ts, a_start, a_end, sc)

        # Walk-Forward per Kuartal (90H)
        n_q = max(1, int((a_end - a_start) // (90 * day_ms)))
        wf_pos = 0
        for q in range(n_q):
            qs = a_start + q * 90 * day_ms
            qe = min(a_end, qs + 90 * day_ms)
            if run_sim_trap(data_map, coin_pool, specs, all_ts, qs, qe, sc)["growth"] > 0:
                wf_pos += 1

        # Rolling 12 Bulan (12 titik start x 360H)
        span_roll = max(1, (a_end - 360 * day_ms) - a_start)
        r_gs, r_dds = [], []
        for k in range(12):
            rs = a_start + int(span_roll * k / 11.0)
            re = min(a_end, rs + 360 * day_ms)
            rr = run_sim_trap(data_map, coin_pool, specs, all_ts, rs, re, sc)
            r_gs.append(rr["growth"])
            r_dds.append(rr["max_dd"])
        r_gs.sort()
        r_pos = sum(1 for g in r_gs if g > 0)
        r_med = percentile(r_gs, 50)
        r_wdd = max(r_dds) if r_dds else 0.0

        mc = run_mc_full(rf["ret_fracs"], n_runs=MC_RUNS)
        out.append(
            f"| **{sc['label']}** | `{r1['growth']:+.1f}%` | `{r2['growth']:+.1f}%` | "
            f"**{rf['growth']:+.1f}%** ({rf['tot']} / {rf['wr']:.1f}% / PF {rf['pf']:.2f} / -{rf['max_dd']:.1f}%) | "
            f"`{wf_pos}/{n_q}` | `{r_pos}/12` / `{r_med:+.1f}%` / `-{r_wdd:.1f}%` | "
            f"`{mc['bt_prob']:.1f}%` / `{mc['bt_p5']:+.1f}%` / `{mc['bt_med']:+.1f}%` / `-{mc['sh_dd95']:.1f}%` / `{mc['sh_dd50']:.1f}%` |"
        )
    return out


def main():
    end_ms = int(time.time() * 1000)
    start_ms = end_ms - TEST_DAYS * 86_400_000
    print(f"🧪 BACKTEST SWEET SPOT TRAP BREAKOUT (1H STOP-MARKET | {TEST_DAYS} Hari | 4 Metode Uji)...")

    alt_coins = screen_altcoins_2y(top_n=10)
    all_coins = sorted(set(alt_coins + CORE_8_COINS))
    specs = fetch_specs(all_coins)

    data_map = {}
    for sym in all_coins:
        print(f"  ⬇️ Fetch 1H & 4H {sym}...")
        k1 = fetch_klines(sym, 60, start_ms - 150 * 3_600_000, end_ms)
        k4 = fetch_klines(sym, 240, start_ms - 220 * 14_400_000, end_ms)
        if k1 and k4:
            data_map[sym] = precompute_coin(k1, k4)

    alt_valid = [s for s in alt_coins if s in data_map]
    core_valid = [s for s in CORE_8_COINS if s in data_map]
    all_ts = sorted({ts for s in data_map for ts in data_map[s]["t"] if ts >= start_ms})
    if not all_ts:
        raise SystemExit("❌ Gagal mengambil data Bybit.")

    a_start, a_end = all_ts[0], all_ts[-1]
    lines = [
        "## 🧪 HASIL BACKTEST 2 TAHUN (4 METODE UJI) — SWEET SPOT TRAP BREAKOUT (1H STOP-MARKET)",
        f"- **Rentang Data:** `{fmt_date(a_start)}` s/d `{fmt_date(a_end)}` (`{TEST_DAYS}` Hari) | **Modal:** `${INIT_CAP:.2f}` | **Lev:** `{LEVERAGE}x` | **Biaya:** `0.16%` (Fee + Slippage Stop-Market)",
        f"- **Grup A — Altcoin Volatil 2 Tahun ({len(alt_valid)} koin):** `{', '.join(alt_valid)}`",
        f"- **Grup B — 8 Koin Utama Include BTC ({len(core_valid)} koin):** `{', '.join(core_valid)}`",
        "", "---",
    ]
    lines += evaluate_group_4_methods("1. GRUP A — Altcoin Volatil (High-Momentum 2 Tahun)", alt_valid, data_map, specs, all_ts, a_start, a_end)
    lines += ["", "---"]
    lines += evaluate_group_4_methods("2. GRUP B — 8 Koin Utama (Top 7 + BTC)", core_valid, data_map, specs, all_ts, a_start, a_end)

    report = "\n".join(lines)
    print("\n" + report)
    summary_path = os.getenv("GITHUB_STEP_SUMMARY", "").strip()
    if summary_path:
        with open(summary_path, "a", encoding="utf-8") as f:
            f.write(report + "\n")


if __name__ == "__main__":
    main()
