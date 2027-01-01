#!/usr/bin/env python3
import os
import time
import math
import json
import bisect
import random
import urllib.parse
import urllib.request
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timezone

# ==============================================================================
# BACKTEST BYBIT V5 — KINETIC PULSE V2 (TP 1.00% vs TP 0.85% WR 88%)
# (730 HARI 1-MENIT KRONOLOGIS MURNI · ZERO LOOK-AHEAD · PURE PYTHON 3.11)
# ==============================================================================
# Paradigma:
#   Momentum-Aligned Wholesale Pullback Scaling pada 5 Jendela Likuiditas
#   Institusional (02, 06, 15, 16, 23 UTC; Minggu libur), 8 Altcoin Likuid +
#   BTCUSDT konfirmasi searah, Post-Only Maker Pullback 0.35%, 2-Lapis Ringan
#   [1.0x, 1.5x] (bukan Martingale 6x), Time-Exit 12H, Per-Coin 24H SL Cooldown.
# ==============================================================================

BYBIT_BASE = os.getenv("BYBIT_API_BASE", "https://api.bybit.com").rstrip("/")
RELAY_SECRET = os.getenv("RELAY_SECRET", "").strip()
SCAN_DAYS = int(os.getenv("SCAN_DAYS", "730"))
MC_RUNS = int(os.getenv("MC_RUNS", "2000"))
MAX_WORKERS = int(os.getenv("MAX_WORKERS", "8"))
FX_IDR = float(os.getenv("FX_IDR", "18495"))

P8_SYMBOLS = [
    "ETHUSDT", "SOLUSDT", "XRPUSDT", "DOGEUSDT",
    "BNBUSDT", "AVAXUSDT", "LINKUSDT", "SUIUSDT",
]
BTC_SYMBOL = "BTCUSDT"

INIT_CAP = 60.0
FEE_MAKER_SIDE = 0.0002
FEE_TAKER_SIDE = 0.00055
LEVERAGE_KP = 15
MIN_ORDER_USD = 5.0

# Parameter Inti Sinyal KINETIC PULSE V2
ACTIVE_HOURS_UTC = {2, 6, 15, 16, 23}
NO_SUNDAY = True
R1H_MIN = 0.006          # >= 0.60% return 1H
R4H_MIN = 0.012          # >= 1.20% return 4H
BTC_R1H_MIN = 0.002      # >= 0.20% konfirmasi BTC 1H searah
CVD_1H_MIN = 0.05        # >= 0.05 signed-volume flow 1H searah
FUND_VETO = 0.0005       # Veto sisi pembayar >= 0.05%
ENTRY_TTL_MINS = 30
STEP2_PCT = 0.009        # Jarak L2 = 0.90% dari L1
TIME_EXIT_MINS = 720     # 12 Jam murni intraday
SL_COOLDOWN_MINS = 1440  # 24 Jam cooldown per-koin setelah SL
MAX_SLOTS = 4

# Matriks 12 Skenario KINETIC PULSE V2 (Flat, Plateau, Pure-1L, Mode A/B/A+/B+):
# (label, lim_off, tp1, tpa, sl, layers, ratio, mode, scale_cap, cd_mins)
KP_CONFIGS = [
    ("K0. Flat $60 · TP 1.00% (Ratio 0.35 · Baseline)",       0.0035, 0.0100, 0.006500, 0.045, (1.0, 1.5), 0.35, "none",     1.0,  1440),
    ("K1. Flat $60 · TP 0.85% (Ratio 0.35 · WR 88%)",         0.0035, 0.0085, 0.005525, 0.045, (1.0, 1.5), 0.35, "none",     1.0,  1440),
    ("K2. Plateau · LimOff 0.25% · TP 1.00% (Flat)",          0.0025, 0.0100, 0.006500, 0.045, (1.0, 1.5), 0.35, "none",     1.0,  1440),
    ("K3. Plateau · LimOff 0.45% · TP 1.00% (Flat)",          0.0045, 0.0100, 0.006500, 0.045, (1.0, 1.5), 0.35, "none",     1.0,  1440),
    ("K4. Pure 1-Layer (Zero DCA) · TP 0.90% · SL 4.2%",      0.0045, 0.0090, 0.009000, 0.042, (1.5,),     0.35, "none",     1.0,  1440),
    ("K5. Mode A (Hybrid 50/50 · Ratio 0.45) · TP 1.00%",     0.0035, 0.0100, 0.006500, 0.045, (1.0, 1.5), 0.45, "hybrid50", 10.0, 1440),
    ("K6. Mode A (Hybrid 50/50 · Ratio 0.45) · TP 0.85%",     0.0035, 0.0085, 0.005525, 0.045, (1.0, 1.5), 0.45, "hybrid50", 10.0, 1440),
    ("K7. Mode B (Full Compound · Ratio 0.45) · TP 1.00%",    0.0035, 0.0100, 0.006500, 0.045, (1.0, 1.5), 0.45, "full",     25.0, 1440),
    ("K8. Mode B (Full Compound · Ratio 0.45) · TP 0.85%",    0.0035, 0.0085, 0.005525, 0.045, (1.0, 1.5), 0.45, "full",     25.0, 1440),
    ("K9. Mode A+ (Hybrid 50/50 · Ratio 0.55) · TP 0.85%",    0.0035, 0.0085, 0.005525, 0.045, (1.0, 1.5), 0.55, "hybrid50", 10.0, 1440),
    ("K10. Mode B+ (Full Compound · Ratio 0.55) · TP 0.85%",  0.0035, 0.0085, 0.005525, 0.045, (1.0, 1.5), 0.55, "full",     25.0, 1440),
    ("K11. Mode B+ (Full Compound · Ratio 0.55) · TP 1.00%",  0.0035, 0.0100, 0.006500, 0.045, (1.0, 1.5), 0.55, "full",     25.0, 1440),
]


def fmt_date(ts_ms):
    return datetime.fromtimestamp(ts_ms / 1000.0, tz=timezone.utc).strftime("%Y-%m-%d")


def fmt_ym(ts_ms):
    return datetime.fromtimestamp(ts_ms / 1000.0, tz=timezone.utc).strftime("%Y-%m")


def fmt_rp(usd_val):
    rp = usd_val * FX_IDR
    sign = "+" if rp > 0 else ("-" if rp < 0 else "")
    a = abs(rp)
    if a >= 1_000_000:
        return f"{sign}Rp{a / 1_000_000:.2f}jt"
    return f"{sign}Rp{a / 1_000:.0f}rb"


def round_step_floor(val, step):
    return val if step <= 0 else math.floor((val + 1e-12) / step) * step


def round_step_ceil(val, step):
    return val if step <= 0 else math.ceil((val - 1e-12) / step) * step


def _headers():
    h = {"Accept": "application/json", "User-Agent": "KineticPulseV2Bybit/1.0"}
    if RELAY_SECRET:
        h["x-relay-secret"] = RELAY_SECRET
    return h


def api_get(path, params=None):
    qs = urllib.parse.urlencode(params or {})
    url = f"{BYBIT_BASE}{path}" + (f"?{qs}" if qs else "")
    for attempt in range(4):
        req = urllib.request.Request(url, headers=_headers(), method="GET")
        try:
            with urllib.request.urlopen(req, timeout=25) as resp:
                j = json.loads(resp.read().decode())
                if j.get("retCode") == 0:
                    return j.get("result", {})
        except Exception as e:
            if attempt == 3:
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
                "min_qty": float(lot.get("minOrderQty", 0.001) or 0.001),
                "qty_step": float(lot.get("qtyStep", 0.001) or 0.001),
                "min_notional": float(lot.get("minNotionalValue", MIN_ORDER_USD) or MIN_ORDER_USD),
                "max_lev": int(float(lev.get("maxLeverage", 50) or 50)),
            }
    return specs


def fetch_funding_history(symbol, start_ms, end_ms):
    rows = {}
    cur_end = end_ms
    max_pages = int((end_ms - start_ms) / (200 * 8 * 3_600_000)) + 15
    for _ in range(max_pages):
        res = api_get("/v5/market/funding/history", {
            "category": "linear", "symbol": symbol,
            "limit": 200, "endTime": cur_end,
        })
        raw = res.get("list", [])
        if not raw:
            break
        oldest = None
        for r in raw:
            ts = int(r["fundingRateTimestamp"])
            rate = float(r["fundingRate"])
            if ts >= start_ms - 86_400_000:
                rows[ts] = rate
            if oldest is None or ts < oldest:
                oldest = ts
        if oldest is None or oldest <= start_ms - 86_400_000:
            break
        cur_end = oldest - 1
        time.sleep(0.02)
    sorted_items = sorted(rows.items(), key=lambda x: x[0])
    return {"ts": [x[0] for x in sorted_items], "rate": [x[1] for x in sorted_items]}


def fetch_15m_klines(symbol, start_ms, end_ms):
    """Tarik candle 15m termasuk turnover (r[6]) untuk estimasi order-flow CVD 1H."""
    all_rows = {}
    cur_end = end_ms
    max_pages = int((end_ms - start_ms) / (1000 * 900_000)) + 8
    for _ in range(max_pages):
        res = api_get("/v5/market/kline", {
            "category": "linear", "symbol": symbol,
            "interval": "15", "limit": 1000, "end": cur_end,
        })
        raw = res.get("list", [])
        if not raw:
            break
        oldest = None
        for r in raw:
            ts = int(r[0])
            if ts >= start_ms:
                # [startTime, open, high, low, close, volume, turnover]
                qv = float(r[6]) if len(r) > 6 else float(r[5]) * float(r[4])
                all_rows[ts] = (ts, float(r[1]), float(r[2]), float(r[3]), float(r[4]), qv)
            if oldest is None or ts < oldest:
                oldest = ts
        if oldest is None or oldest <= start_ms:
            break
        cur_end = oldest - 1
        time.sleep(0.02)
    rows = sorted(all_rows.values(), key=lambda x: x[0])
    return {
        "t": [x[0] for x in rows], "o": [x[1] for x in rows],
        "h": [x[2] for x in rows], "l": [x[3] for x in rows],
        "c": [x[4] for x in rows], "qv": [x[5] for x in rows],
    }


def fetch_1m_block(symbol, block_start_ms, block_end_ms):
    res = api_get("/v5/market/kline", {
        "category": "linear", "symbol": symbol,
        "interval": "1", "limit": 1000,
        "start": block_start_ms, "end": block_end_ms,
    })
    raw = res.get("list", [])
    bars = {}
    for r in raw:
        ts = int(r[0])
        if block_start_ms <= ts <= block_end_ms:
            bars[ts] = (float(r[1]), float(r[2]), float(r[3]), float(r[4]))
    time.sleep(0.025)
    return bars


def get_last_settled_funding(fund_series, decision_ts_ms):
    ts_list = fund_series.get("ts", [])
    if not ts_list:
        return 0.0001
    idx = bisect.bisect_left(ts_list, decision_ts_ms) - 1
    return fund_series["rate"][idx] if idx >= 0 else 0.0001


def calc_real_funding_cost_pct(fund_series, entry_ts_ms, exit_ts_ms, direction):
    ts_list = fund_series.get("ts", [])
    rates = fund_series.get("rate", [])
    if not ts_list:
        eight_h = 8 * 3_600_000
        first_s = ((entry_ts_ms // eight_h) + 1) * eight_h
        cnt = 0 if first_s > exit_ts_ms else int((exit_ts_ms - first_s) // eight_h) + 1
        return cnt * 0.0001 if direction == "LONG" else -cnt * 0.0001
    lo = bisect.bisect_right(ts_list, entry_ts_ms)
    hi = bisect.bisect_right(ts_list, exit_ts_ms)
    total_rate = 0.0
    for i in range(lo, hi):
        r = rates[i]
        total_rate += r if direction == "LONG" else -r
    return total_rate


def prepare_symbol_features(kl):
    """Hitung fitur 15m strictly closed (ret_1h, ret_4h, cvd_1h)."""
    t, o, h, l, c, qv = kl["t"], kl["o"], kl["h"], kl["l"], kl["c"], kl["qv"]
    n = len(t)
    ret1h = [0.0] * n
    ret4h = [0.0] * n
    cvd_usd = [0.0] * n
    cvd1h = [0.0] * n
    for i in range(n):
        rng = h[i] - l[i]
        # Signed-body order-flow proxy pada candle 15m yang sudah tutup
        cvd_usd[i] = qv[i] * ((c[i] - o[i]) / rng) if rng > 1e-12 else 0.0
        if i >= 4 and c[i - 4] > 0:
            ret1h[i] = (c[i] - c[i - 4]) / c[i - 4]
            q_sum = qv[i - 3] + qv[i - 2] + qv[i - 1] + qv[i]
            d_sum = cvd_usd[i - 3] + cvd_usd[i - 2] + cvd_usd[i - 1] + cvd_usd[i]
            cvd1h[i] = (d_sum / q_sum) if q_sum > 1.0 else 0.0
        if i >= 16 and c[i - 16] > 0:
            ret4h[i] = (c[i] - c[i - 16]) / c[i - 16]
    return {"t": t, "c": c, "ret_1h": ret1h, "ret_4h": ret4h, "cvd_1h": cvd1h}


def merge_1m_windows(windows, max_span_ms=980 * 60_000):
    if not windows:
        return []
    wins = sorted(windows)
    blocks = []
    cur_s, cur_e = wins[0]
    for s, e in wins[1:]:
        if s <= cur_e + 15 * 60_000 and (max(cur_e, e) - cur_s) <= max_span_ms:
            cur_e = max(cur_e, e)
        else:
            blocks.append((cur_s, cur_e))
            cur_s, cur_e = s, e
    blocks.append((cur_s, cur_e))
    return blocks


def extract_kp_candidates_and_1m(features_by_sym, btc_feat, funding_by_sym, start_ms, end_ms):
    """Kumpulkan seluruh kandidat sinyal KINETIC PULSE V2 + tarik blok 1-menit paralel."""
    btc_t_map = {ts: idx for idx, ts in enumerate(btc_feat["t"])}
    cands = []
    all_blocks = []

    for sym, f in features_by_sym.items():
        t, c, r1h, r4h, cvd1h = f["t"], f["c"], f["ret_1h"], f["ret_4h"], f["cvd_1h"]
        fser = funding_by_sym.get(sym, {"ts": [], "rate": []})
        wins = []
        for i in range(20, len(t) - 55):
            ts_bar = t[i]
            sig_close_ms = ts_bar + 900_000  # Keputusan tepat saat candle 15m tutup
            if sig_close_ms < start_ms - 86_400_000 or sig_close_ms > end_ms:
                continue

            dt = datetime.fromtimestamp(sig_close_ms / 1000.0, tz=timezone.utc)
            if NO_SUNDAY and dt.weekday() == 6:
                continue
            if dt.hour not in ACTIVE_HOURS_UTC:
                continue

            bi = btc_t_map.get(ts_bar)
            if bi is None:
                continue
            br1h = btc_feat["ret_1h"][bi]
            last_fr = get_last_settled_funding(fser, sig_close_ms)

            direction = None
            if r1h[i] >= R1H_MIN and r4h[i] >= R4H_MIN and br1h >= BTC_R1H_MIN and cvd1h[i] >= CVD_1H_MIN and last_fr < FUND_VETO:
                direction = "LONG"
            elif r1h[i] <= -R1H_MIN and r4h[i] <= -R4H_MIN and br1h <= -BTC_R1H_MIN and cvd1h[i] <= -CVD_1H_MIN and last_fr > -FUND_VETO:
                direction = "SHORT"
            if not direction:
                continue

            cands.append({
                "sym": sym,
                "dir": direction,
                "sig_close_ms": sig_close_ms,
                "c15": c[i],
                "last_fr": last_fr,
            })
            wins.append((sig_close_ms, sig_close_ms + (ENTRY_TTL_MINS + TIME_EXIT_MINS + 10) * 60_000))

        for bs, be in merge_1m_windows(wins):
            all_blocks.append((sym, bs, be))

    bars_1m_by_sym = {sym: {} for sym in features_by_sym.keys()}
    print(f"  ⏱️ Tarik cepat {len(all_blocks)} blok 1-menit (P8 KINETIC PULSE V2, {MAX_WORKERS} worker)...")
    done = 0
    with ThreadPoolExecutor(max_workers=MAX_WORKERS) as ex:
        futs = {ex.submit(fetch_1m_block, sym, bs, be): sym for sym, bs, be in all_blocks}
        for fut in as_completed(futs):
            sym = futs[fut]
            try:
                bars_1m_by_sym[sym].update(fut.result())
            except Exception as e:
                print(f"  ⚠️ Error blok 1m {sym}: {e}")
            done += 1
            if done % 250 == 0 or done == len(all_blocks):
                print(f"     ... progres 1m: {done}/{len(all_blocks)} blok selesai")

    cands.sort(key=lambda x: (x["sig_close_ms"], x["sym"]))
    return cands, bars_1m_by_sym


def simulate_kp_trade_1m(cand, bars_1m, fund_series, lim_off, tp1, tpa, sl, layers):
    """SOP Aturan 2, 4, 5: Limit-Cross Fill, Anti Same-Minute TP, SL-First Konservatif, Real Funding."""
    is_long = (cand["dir"] == "LONG")
    sig_ms = cand["sig_close_ms"]
    l1_px = cand["c15"] * (1.0 - lim_off) if is_long else cand["c15"] * (1.0 + lim_off)

    # 1. Tunggu fill Post-Only Maker dalam TTL 30 menit (strict cross!)
    entry_ts = None
    for m in range(ENTRY_TTL_MINS):
        ts = sig_ms + m * 60_000
        bar = bars_1m.get(ts)
        if not bar:
            continue
        op, hi, lo, cl = bar
        if (is_long and op >= l1_px and lo < l1_px) or ((not is_long) and op <= l1_px and hi > l1_px):
            entry_ts = ts
            break
    if entry_ts is None:
        return None

    n_layers = len(layers)
    l2_px = l1_px * (1.0 - STEP2_PCT) if is_long else l1_px * (1.0 + STEP2_PCT)
    sl_px = l1_px * (1.0 - sl) if is_long else l1_px * (1.0 + sl)

    filled = 1
    tot_units = layers[0]
    tot_cost = layers[0] * l1_px
    last_close = l1_px
    exit_ts = entry_ts + TIME_EXIT_MINS * 60_000
    exit_px = l1_px
    exit_fee, taker_sides = FEE_TAKER_SIDE, 1.0
    reason = "TIME"

    # Cek SL konservatif di menit fill (TP DILARANG di menit fill!)
    b0 = bars_1m.get(entry_ts)
    if b0 and ((is_long and b0[2] <= sl_px) or ((not is_long) and b0[1] >= sl_px)):
        exit_ts, exit_px = entry_ts, sl_px
        exit_fee, taker_sides, reason = FEE_TAKER_SIDE, 1.0, "SL"
    else:
        for m in range(1, TIME_EXIT_MINS + 1):
            ts = entry_ts + m * 60_000
            bar = bars_1m.get(ts)
            if not bar:
                continue
            op, hi, lo, cl = bar
            last_close = cl
            added_this_min = False

            # Cek L2 Maker strict cross
            if filled < n_layers:
                hit_l2 = (op >= l2_px and lo < l2_px) if is_long else (op <= l2_px and hi > l2_px)
                if hit_l2:
                    u = layers[1]
                    tot_units += u
                    tot_cost += u * l2_px
                    filled = 2
                    added_this_min = True

            # Urutan SL-First Konservatif intra-bar
            if (lo <= sl_px) if is_long else (hi >= sl_px):
                exit_ts = ts
                exit_px = min(op, sl_px) if is_long else max(op, sl_px)
                exit_fee, taker_sides, reason = FEE_TAKER_SIDE, 1.0, "SL"
                break

            # Anti Same-Minute TP (strict cross untuk Maker TP)
            if not added_this_min:
                avg_e = tot_cost / tot_units
                tp_pct = tp1 if filled == 1 else tpa
                tp_px = avg_e * (1.0 + tp_pct) if is_long else avg_e * (1.0 - tp_pct)
                if (hi > tp_px) if is_long else (lo < tp_px):
                    exit_ts, exit_px = ts, tp_px
                    exit_fee, taker_sides, reason = FEE_MAKER_SIDE, 0.0, "TP"
                    break
        else:
            exit_px = last_close

    avg_entry = tot_cost / tot_units
    gross_pct = ((exit_px - avg_entry) / avg_entry) if is_long else ((avg_entry - exit_px) / avg_entry)
    return {
        "entry_ts": entry_ts,
        "exit_ts": exit_ts,
        "entry_px": avg_entry,
        "gross_pct": gross_pct,
        "base_fee_rt": FEE_MAKER_SIDE + exit_fee,
        "taker_sides": taker_sides,
        "size_mult": tot_units,
        "max_mult": sum(layers),
        "reason": reason,
        "real_fund_cost_pct": calc_real_funding_cost_pct(fund_series, entry_ts, exit_ts, cand["dir"]),
    }


def precompute_outcomes(cands, bars_1m_by_sym, funding_by_sym, unique_exit_keys):
    """Prekomputasi simulasi 1m per kombinasi (lim_off, tp1, tpa, sl, layers) agar multi-skenario super cepat."""
    cache = {}
    for key in unique_exit_keys:
        lim_off, tp1, tpa, sl, layers = key
        out_list = []
        for c in cands:
            res = simulate_kp_trade_1m(
                c, bars_1m_by_sym.get(c["sym"], {}),
                funding_by_sym.get(c["sym"], {"ts": [], "rate": []}),
                lim_off, tp1, tpa, sl, layers,
            )
            if res is not None:
                out_list.append((c["sym"], c["dir"], res))
        out_list.sort(key=lambda x: (x[2]["entry_ts"], x[0]))
        cache[key] = out_list
    return cache


def run_sim_kp(precomp_trades, specs, start_ms, end_ms,
               ratio=0.35, mode="none", scale_cap=1.0, cd_mins=1440,
               fund_mult=1.0, slippage_taker=0.0002):
    """SOP Aturan 1 & 6: Settlement Kronologis Murni (exit_ts <= cur_ts) + Dynamic Down-Scale + TWRR MaxDD."""
    eq = INIT_CAP
    base_cap = INIT_CAP
    vault = 0.0
    twrr_nav, twrr_peak, max_dd = 1.0, 1.0, 0.0
    max_dd_usd, max_dd_peak = 0.0, INIT_CAP
    eq_peak = INIT_CAP

    trades_log, ret_fracs, closed_meta = [], [], []
    day_pnl, day_start_eq = {}, {}
    month_stats = {}
    active_pos = []
    sym_busy_until = {}
    sym_sl_cd = {}

    cur_loss_streak, max_loss_streak = 0, 0
    cur_loss_usd, max_loss_usd = 0.0, 0.0
    cur_loss_start_eq, max_loss_pct = INIT_CAP, 0.0
    cur_loss_start_dt, max_loss_period = "", "-"
    cur_sl_streak, max_sl_streak = 0, 0
    cur_sl_usd, max_sl_usd = 0.0, 0.0

    def flush_closed_until(cur_ts):
        nonlocal eq, base_cap, vault, twrr_nav, twrr_peak, max_dd, max_dd_usd, max_dd_peak, eq_peak
        nonlocal cur_loss_streak, max_loss_streak, cur_loss_usd, max_loss_usd
        nonlocal cur_loss_start_eq, max_loss_pct, cur_loss_start_dt, max_loss_period
        nonlocal cur_sl_streak, max_sl_streak, cur_sl_usd, max_sl_usd

        still_open, closing_now = [], []
        for pos in active_pos:
            if pos["exit_ts"] <= cur_ts:
                closing_now.append(pos)
            else:
                still_open.append(pos)
        closing_now.sort(key=lambda p: p["exit_ts"])

        for pos in closing_now:
            eq_before = max(0.01, eq)
            pnl_usd = max(-eq_before * 0.95, pos["raw_pnl"])
            eq = max(0.01, eq + pnl_usd)
            fr = max(-0.95, pnl_usd / eq_before)
            ret_fracs.append(fr)

            # TWRR NAV & Drawdown (bebas distorsi WD!)
            twrr_nav *= max(0.0, 1.0 + fr)
            if twrr_nav > twrr_peak:
                twrr_peak = twrr_nav
            dd_pct = (twrr_peak - twrr_nav) / twrr_peak * 100.0
            if dd_pct > max_dd:
                max_dd = dd_pct
            eq_peak = max(eq_peak, eq)
            if (eq_peak - eq) > max_dd_usd:
                max_dd_usd = eq_peak - eq
                max_dd_peak = eq_peak

            dk = fmt_date(pos["exit_ts"])
            if dk not in day_start_eq:
                day_start_eq[dk] = eq_before
                day_pnl[dk] = 0.0
            day_pnl[dk] += pnl_usd

            ym = fmt_ym(pos["exit_ts"])
            if ym not in month_stats:
                month_stats[ym] = {"pnl": 0.0, "trd": 0, "win": 0, "wd": 0.0}
            ms = month_stats[ym]
            ms["pnl"] += pnl_usd
            ms["trd"] += 1
            if pnl_usd > 0.0:
                ms["win"] += 1

            if pos["reason"] == "SL" and cd_mins > 0:
                sym_sl_cd[pos["sym"]] = pos["exit_ts"] + cd_mins * 60_000

            if pnl_usd > 0.0:
                cur_loss_streak, cur_loss_usd, cur_loss_start_dt = 0, 0.0, ""
                cur_sl_streak, cur_sl_usd = 0, 0.0
            else:
                if cur_loss_streak == 0:
                    cur_loss_start_eq = eq_before
                    cur_loss_start_dt = dk
                cur_loss_streak += 1
                cur_loss_usd += pnl_usd
                cur_pct = (abs(cur_loss_usd) / cur_loss_start_eq * 100.0) if cur_loss_start_eq > 0 else 0.0
                if (cur_loss_streak > max_loss_streak) or (cur_loss_streak == max_loss_streak and abs(cur_loss_usd) > abs(max_loss_usd)):
                    max_loss_streak = cur_loss_streak
                    max_loss_usd = cur_loss_usd
                    max_loss_pct = cur_pct
                    max_loss_period = f"{cur_loss_start_dt} s/d {dk}"
                if pos["reason"] == "SL":
                    cur_sl_streak += 1
                    cur_sl_usd += pnl_usd
                    if (cur_sl_streak > max_sl_streak) or (cur_sl_streak == max_sl_streak and abs(cur_sl_usd) > abs(max_sl_usd)):
                        max_sl_streak = cur_sl_streak
                        max_sl_usd = cur_sl_usd
                else:
                    cur_sl_streak, cur_sl_usd = 0, 0.0

            # Akuntansi Compounding & WD strictly pada exit_ts (Aturan 1)
            if mode == "hybrid50":
                while eq - base_cap >= 10.0:
                    eq -= 5.0
                    vault += 5.0
                    ms["wd"] += 5.0
                    if base_cap < INIT_CAP * scale_cap:
                        base_cap = min(INIT_CAP * scale_cap, base_cap + 5.0)
                    eq_peak = min(eq_peak, eq)
            elif mode == "full":
                base_cap = min(INIT_CAP * scale_cap, max(INIT_CAP, eq))

            trades_log.append(pnl_usd)
            closed_meta.append({"exit_ts": pos["exit_ts"], "pnl": pnl_usd, "fr": fr})
        active_pos[:] = still_open

    for sym, direction, out in precomp_trades:
        ts = out["entry_ts"]
        if ts < start_ms or ts > end_ms:
            continue

        flush_closed_until(ts)
        if eq < 5.0:
            break
        if len(active_pos) >= MAX_SLOTS:
            continue
        if sym_busy_until.get(sym, 0) > ts:
            continue
        if sym_sl_cd.get(sym, 0) > ts:
            continue

        # Dynamic Down-Scale (Aturan 6)
        eff_cap = min(base_cap, eq)
        target_notional = eff_cap * ratio
        sp = specs.get(sym, {"min_qty": 0.001, "qty_step": 0.001, "min_notional": MIN_ORDER_USD, "max_lev": 50})
        px = out["entry_px"]
        if target_notional < sp["min_notional"]:
            continue

        base_qty = max(sp["min_qty"], round_step_floor(target_notional / px, sp["qty_step"]))
        if base_qty * px < sp["min_notional"]:
            base_qty = max(sp["min_qty"], round_step_ceil(sp["min_notional"] / px, sp["qty_step"]))

        total_qty = round_step_floor(base_qty * out["size_mult"], sp["qty_step"])
        notional = total_qty * px
        max_notional = base_qty * out["max_mult"] * px
        eff_lev = min(LEVERAGE_KP, sp["max_lev"])

        open_max_not = sum(p["max_not"] for p in active_pos)
        if (open_max_not + max_notional) / float(eff_lev) > eq * 0.85:
            continue

        fee_cost_pct = out["base_fee_rt"] + (out["taker_sides"] * slippage_taker)
        raw_fc = out["real_fund_cost_pct"]
        eff_fc = (raw_fc * fund_mult) if raw_fc > 0 else raw_fc
        raw_pnl = notional * (out["gross_pct"] - fee_cost_pct - eff_fc)

        active_pos.append({
            "sym": sym, "dir": direction, "exit_ts": out["exit_ts"],
            "raw_pnl": raw_pnl, "max_not": max_notional, "reason": out["reason"],
        })
        sym_busy_until[sym] = out["exit_ts"]

    flush_closed_until(end_ms + 30 * 86_400_000)

    tot = len(trades_log)
    wins = [x for x in trades_log if x > 0]
    losses = [x for x in trades_log if x <= 0]
    wr = (len(wins) / tot * 100.0) if tot > 0 else 0.0
    gw, gl = sum(wins), abs(sum(losses))
    pf = (gw / gl) if gl > 0 else (99.0 if gw > 0 else 0.0)
    wealth = eq + vault
    growth = (wealth - INIT_CAP) / INIT_CAP * 100.0
    months = max(1.0, (end_ms - start_ms) / (30.4375 * 86_400_000.0))
    worst_day_pct = min(
        ((dp / day_start_eq[dk]) * 100.0 for dk, dp in day_pnl.items() if day_start_eq[dk] > 0),
        default=0.0,
    )
    worst_day_usd = min(day_pnl.values(), default=0.0)

    return {
        "tot": tot, "wr": wr, "pf": pf,
        "max_dd": max_dd, "max_dd_usd": max_dd_usd, "max_dd_peak": max_dd_peak,
        "eq": eq, "base_cap": base_cap, "vault": vault, "wealth": wealth, "growth": growth,
        "avg_usd_mo": (wealth - INIT_CAP) / months,
        "ret_fracs": ret_fracs, "closed_meta": closed_meta,
        "worst_day_pct": worst_day_pct, "worst_day_usd": worst_day_usd,
        "max_loss_streak": max_loss_streak, "max_loss_usd": max_loss_usd,
        "max_loss_pct": max_loss_pct, "max_loss_period": max_loss_period,
        "max_sl_streak": max_sl_streak, "max_sl_usd": max_sl_usd,
        "month_stats": month_stats,
    }


def run_mc(ret_fracs, n_runs=2000, seed=42):
    if not ret_fracs:
        return {"bt_prob": 0.0, "sh_dd50": 0.0}
    rng = random.Random(seed)
    sh_dds = []
    for _ in range(n_runs):
        seq = ret_fracs[:]
        rng.shuffle(seq)
        nav, pk, mdd = 1.0, 1.0, 0.0
        for r in seq:
            nav = max(1e-6, nav * (1.0 + r))
            if nav > pk:
                pk = nav
            mdd = max(mdd, (pk - nav) / pk * 100.0)
        sh_dds.append(mdd)
    n_len = len(ret_fracs)
    bt_pos = 0
    for _ in range(n_runs):
        nav = 1.0
        for r in rng.choices(ret_fracs, k=n_len):
            nav = max(1e-6, nav * (1.0 + r))
        if nav > 1.0:
            bt_pos += 1
    return {
        "bt_prob": bt_pos / float(n_runs) * 100.0,
        "sh_dd50": sum(1 for d in sh_dds if d >= 50.0) / float(n_runs) * 100.0,
    }


def eval_row(cfg, cache, specs, start_ms, mid_ms, end_ms, fund_mult=1.0, slip=0.0002, prefix=""):
    lbl, lim_off, tp1, tpa, sl, layers, ratio, mode, scap, cd_m = cfg
    key = (lim_off, tp1, tpa, sl, layers)
    pre = cache[key]
    day_ms = 86_400_000
    roll_win = 90 if SCAN_DAYS >= 365 else 60
    span_roll = max(1, (end_ms - roll_win * day_ms) - start_ms)

    kw = dict(ratio=ratio, mode=mode, scale_cap=scap, cd_mins=cd_m, fund_mult=fund_mult, slippage_taker=slip)
    y1 = run_sim_kp(pre, specs, start_ms, mid_ms, **kw)
    y2 = run_sim_kp(pre, specs, mid_ms, end_ms, **kw)
    r = run_sim_kp(pre, specs, start_ms, end_ms, **kw)

    r_pos, r_wdd = 0, 0.0
    for k in range(12):
        rs = start_ms + int(span_roll * k / 11.0)
        rr = run_sim_kp(pre, specs, rs, min(end_ms, rs + roll_win * day_ms), **kw)
        if rr["growth"] > 0:
            r_pos += 1
        r_wdd = max(r_wdd, rr["max_dd"])
    mc = run_mc(r["ret_fracs"], MC_RUNS)

    both_pos = (y1["growth"] > 0 and y2["growth"] > 0)
    is_go = (
        both_pos and r["pf"] >= 1.15 and r["max_dd"] <= 40.0
        and r_pos >= 9 and mc["bt_prob"] >= 85.0 and mc["sh_dd50"] < 5.0
        and abs(r["worst_day_pct"]) <= 30.0 and r["tot"] >= 300
    )
    is_batas = (
        both_pos and r["pf"] >= 1.10 and r["max_dd"] <= 45.0
        and r_pos >= 7 and mc["bt_prob"] >= 75.0 and mc["sh_dd50"] <= 15.0
        and r["tot"] >= 150
    )
    verdict = "✅ **GO**" if is_go else ("⚠️ **BATAS**" if is_batas else "❌ **NO-GO**")

    row = (
        f"| **{prefix}{lbl}** | `{y1['growth']:+.1f}%` / `{y2['growth']:+.1f}%` | "
        f"**`${r['avg_usd_mo']:+.2f}/bln`** (`{fmt_rp(r['avg_usd_mo'])}`) | "
        f"WD `${r['vault']:.0f}` + Eq `${r['eq']:.0f}` → **${r['wealth']:.2f} (`{r['growth']:+.1f}%`)** | "
        f"`{r['tot']}` | **{r['wr']:.1f}%** / PF {r['pf']:.2f} / `-{r['max_dd']:.1f}%` | "
        f"`{r['worst_day_pct']:+.1f}%` | `{r_pos}/12` / `-{r_wdd:.1f}%` | "
        f"`{mc['bt_prob']:.1f}%` / **`{mc['sh_dd50']:.1f}%`** | {verdict} |"
    )
    return row, r, mc, is_go


def build_report(cache, specs, start_ms, end_ms):
    mid_ms = start_ms + (end_ms - start_ms) // 2
    hdr = (
        "| Skenario `KINETIC PULSE V2` (`P8 · 02/06/15/16/23 UTC`, Modal `$60`) | Thn 1 / Thn 2 | Avg Profit/Bln (`Rp`) | "
        "WD + Equity → Total Wealth | Trd | WR / PF / TWRR MaxDD | Worst Day | "
        "Roll 12x90H (`Pos / WorstDD`) | MC 2000x (`Prob / DD>=50%`) | Verdict |"
    )
    sep = "| :--- | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :---: |"

    lines = [
        f"## ⚡ BACKTEST BYBIT V5 — `KINETIC PULSE V2` ({SCAN_DAYS} HARI 1-MENIT KRONOLOGIS MURNI)",
        f"- **Rentang Data:** `{fmt_date(start_ms)}` s/d `{fmt_date(end_ms)}` | **Kurs:** `Rp {FX_IDR:,.0f}/USD` | **Settlement:** 100% `exit_ts <= ts`.",
        f"- **Spesifikasi Inti:** `P8` + `BTCUSDT` searah, `02/06/15/16/23 UTC` (Minggu libur), Post-Only Maker Pullback `0.35%`, 2-Lapis `[1.0x, 1.5x]` (step `0.9%`), `Time-Exit 12H`, `SL Cooldown 24H`.",
        "",
        "### 💎 BAGIAN 1: S1 Realistis (Funding Riil Bybit + Slip `0.02%`) — 12 Skenario",
        hdr, sep,
    ]

    s1_map = {}
    for cfg in KP_CONFIGS:
        row, r, mc, ok = eval_row(cfg, cache, specs, start_ms, mid_ms, end_ms, 1.0, 0.0002)
        lines.append(row)
        s1_map[cfg[0]] = (r, mc, ok)

    lines.extend([
        "",
        "### 🔥 BAGIAN 2: Stress-Test S2 (Funding Bayar 2× + Slip `0.05%`) — Seluruh 12 Skenario",
        hdr, sep,
    ])
    s2_map = {}
    for cfg in KP_CONFIGS:
        row2, r2, mc2, ok2 = eval_row(cfg, cache, specs, start_ms, mid_ms, end_ms, 2.0, 0.0005, prefix="[S2] ")
        lines.append(row2)
        s2_map[cfg[0]] = (r2, mc2, ok2)

    # BAGIAN 3: Walk-Forward 6 Blok Kronologis (K0 TP 1.00% vs K1 TP 0.85%, S2 Stress)
    lines.extend([
        "",
        "### 🧭 BAGIAN 3: Walk-Forward 6 Blok Kronologis (`K0 TP 1.00%` vs `K1 TP 0.85%` · S2 Stress)",
        "| Blok Kronologis | `K0 TP 1.00%` (Trd / WR / PF / Ret) | `K1 TP 0.85%` (Trd / WR / PF / Ret) |",
        "| :--- | :---: | :---: |",
    ])
    r_k0 = s2_map[KP_CONFIGS[0][0]][0]["closed_meta"]
    r_k1 = s2_map[KP_CONFIGS[1][0]][0]["closed_meta"]
    span6 = max(1, (end_ms - start_ms) // 6)
    wf0_p, wf1_p = 0, 0
    for b in range(6):
        bs = start_ms + b * span6
        be = start_ms + (b + 1) * span6 if b < 5 else end_ms + 1
        cells = []
        for idx_r, meta in enumerate([r_k0, r_k1]):
            sub = [x for x in meta if bs <= x["exit_ts"] < be]
            n = len(sub)
            wr = (sum(1 for x in sub if x["pnl"] > 0) / n * 100.0) if n > 0 else 0.0
            gw = sum(x["pnl"] for x in sub if x["pnl"] > 0)
            gl = abs(sum(x["pnl"] for x in sub if x["pnl"] <= 0))
            pf = gw / gl if gl > 1e-9 else (9.9 if gw > 0 else 0.0)
            nav = 1.0
            for x in sub:
                nav *= max(0.0, 1.0 + x["fr"])
            ret = (nav - 1.0) * 100.0
            if ret > 0:
                if idx_r == 0:
                    wf0_p += 1
                else:
                    wf1_p += 1
            cells.append(f"`{n}`t / `{wr:.1f}%` / PF `{pf:.2f}` / **`{ret:+.1f}%`**")
        lines.append(f"| Blok {b + 1}/6 (`{fmt_date(bs)}`..`{fmt_date(be - 1)}`) | {cells[0]} | {cells[1]} |")
    lines.append(f"- **Walk-Forward Positif (S2):** `K0 TP 1.00%` = **`{wf0_p}/6`** | `K1 TP 0.85%` = **`{wf1_p}/6`**")

    # BAGIAN 4: Rekap Pemenang GO S1 & S2
    winners = []
    for cfg in KP_CONFIGS:
        lbl = cfg[0]
        if s1_map[lbl][2] and s2_map[lbl][2]:
            r1, mc1, _ = s1_map[lbl]
            r2, mc2, _ = s2_map[lbl]
            winners.append((r2["avg_usd_mo"], lbl, r1, r2, mc1, mc2))
    winners.sort(reverse=True)

    lines.extend(["", "### 🏆 BAGIAN 4: Rekap Kandidat Lulus `✅ GO` di S1 & S2 (Diurutkan Profit Stress S2)"])
    for _, lbl, r1, r2, mc1, mc2 in winners:
        lines.append(
            f"- ✅ **`{lbl}`** → S1 `${r1['avg_usd_mo']:+.2f}/bln` ({fmt_rp(r1['avg_usd_mo'])}, `WR {r1['wr']:.1f}%`, `PF {r1['pf']:.2f}`, `DD -{r1['max_dd']:.1f}%`, `MC DD50 {mc1['sh_dd50']:.1f}%`) | "
            f"S2 `${r2['avg_usd_mo']:+.2f}/bln` ({fmt_rp(r2['avg_usd_mo'])}, `WR {r2['wr']:.1f}%`, `PF {r2['pf']:.2f}`, `DD -{r2['max_dd']:.1f}%`, `MC DD50 {mc2['sh_dd50']:.1f}%`)"
        )

    # BAGIAN 5: Audit Pasti SL/Rugi Beruntun Terburuk
    focus_cfgs = [
        ("K5 Mode A · TP 1.00%", KP_CONFIGS[5]),
        ("K7 Mode B · TP 1.00%", KP_CONFIGS[7]),
        ("K10 Mode B+ · TP 0.85%", KP_CONFIGS[10]),
    ]
    lines.extend([
        "",
        "### 📉 BAGIAN 5: Audit Pasti SL/Rugi Beruntun Terburuk (`Max Consecutive Losses` — Kronologis Murni)",
        "| Skenario & Mode | Rugi Beruntun Terburuk | Total Rugi Streak (`$` / `%`) | Periode Streak | SL Penuh Beruntun | TWRR MaxDD | Worst Day (`%` / `$`) |",
        "| :--- | :---: | :---: | :---: | :---: | :---: | :---: |",
    ])
    for short_name, cfg in focus_cfgs:
        for mode_lbl, mp in [("S1 Realistis", s1_map), ("S2 Stress", s2_map)]:
            rr = mp[cfg[0]][0]
            lines.append(
                f"| **{short_name} · {mode_lbl}** | **`{rr['max_loss_streak']}x`** | "
                f"`${rr['max_loss_usd']:+.2f}` ({fmt_rp(rr['max_loss_usd'])}) / `-{rr['max_loss_pct']:.1f}%` | "
                f"`{rr['max_loss_period']}` | `{rr['max_sl_streak']}x` (`${rr['max_sl_usd']:+.2f}`) | "
                f"`-{rr['max_dd']:.1f}%` | `{rr['worst_day_pct']:+.1f}%` (`${rr['worst_day_usd']:+.2f}`) |"
            )

    # BAGIAN 6: Distribusi 3 Bulan Pertama & Rolling Start Kapan Saja
    def pctile(vals, p):
        if not vals:
            return 0.0
        sv = sorted(vals)
        return sv[max(0, min(len(sv) - 1, int(round((len(sv) - 1) * p))))]

    lines.extend([
        "",
        "### 🎲 BAGIAN 6: Distribusi 'Mulai di Bulan Mana Saja' — Rata-Rata Profit/Bln Selama 3 Bulan Pertama",
        "| Skenario & Mode | Blok 3-Bln Profit | Terburuk (Min/Bln) | Konservatif (P25/Bln) | Normal (Median/Bln) | Terbaik (Max/Bln) | Avg Trade/Hari |",
        "| :--- | :---: | :---: | :---: | :---: | :---: | :---: |",
    ])
    active_days = max(1.0, SCAN_DAYS * (6.0 / 7.0))
    for short_name, cfg in focus_cfgs:
        _, lim_off, tp1, tpa, sl, layers, ratio, mode, scap, cd_m = cfg
        pre = cache[(lim_off, tp1, tpa, sl, layers)]
        for mode_lbl, f_mult, slp in [("S1 Realistis", 1.0, 0.0002), ("S2 Stress", 2.0, 0.0005)]:
            kw = dict(ratio=ratio, mode=mode, scale_cap=scap, cd_mins=cd_m, fund_mult=f_mult, slippage_taker=slp)
            day_ms = 86_400_000
            win_90 = 90 * day_ms
            step_30 = 30 * day_ms
            roll3 = []
            cur_s = start_ms
            while cur_s + win_90 <= end_ms:
                rr3 = run_sim_kp(pre, specs, cur_s, cur_s + win_90, **kw)
                roll3.append((rr3["wealth"] - INIT_CAP) / 3.0)
                cur_s += step_30
            pos_cnt = sum(1 for x in roll3 if x > 0)
            tot_blk = max(1, len(roll3))
            full_r = (s1_map if mode_lbl.startswith("S1") else s2_map)[cfg[0]][0]
            lines.append(
                f"| **{short_name} · {mode_lbl}** | `{pos_cnt}/{tot_blk}` (`{pos_cnt / tot_blk * 100:.0f}%`) | "
                f"`${min(roll3, default=0.0):+.2f}/bln` ({fmt_rp(min(roll3, default=0.0))}) | "
                f"`${pctile(roll3, 0.25):+.2f}/bln` ({fmt_rp(pctile(roll3, 0.25))}) | "
                f"**`${pctile(roll3, 0.50):+.2f}/bln`** ({fmt_rp(pctile(roll3, 0.50))}) | "
                f"`${max(roll3, default=0.0):+.2f}/bln` ({fmt_rp(max(roll3, default=0.0))}) | "
                f"`{full_r['tot'] / active_days:.2f} trd/hari` |"
            )

    return "\n".join(lines)


def main():
    end_ms = int(time.time() * 1000)
    start_ms = end_ms - SCAN_DAYS * 86_400_000
    warmup_start_ms = start_ms - 7 * 86_400_000

    print(f"⚡ BACKTEST BYBIT V5 — KINETIC PULSE V2 ({SCAN_DAYS} HARI 1-MENIT KRONOLOGIS MURNI)...")
    specs = fetch_specs(P8_SYMBOLS)
    avail_syms = [s for s in P8_SYMBOLS if s in specs]
    print(f"  📋 Koin P8 aktif di Bybit: {len(avail_syms)}/{len(P8_SYMBOLS)}")

    print(f"  ⬇️ Fetch 15m Kline Jangkar: {BTC_SYMBOL}...")
    btc_kl = fetch_15m_klines(BTC_SYMBOL, warmup_start_ms, end_ms)
    btc_feat = prepare_symbol_features(btc_kl)

    features_by_sym, funding_by_sym = {}, {}
    for idx, sym in enumerate(avail_syms, 1):
        print(f"  ⬇️ Fetch 15m Kline & Funding [{idx}/{len(avail_syms)}]: {sym}...")
        kl = fetch_15m_klines(sym, warmup_start_ms, end_ms)
        if len(kl["t"]) >= 1000:
            features_by_sym[sym] = prepare_symbol_features(kl)
            funding_by_sym[sym] = fetch_funding_history(sym, start_ms, end_ms)

    cands, bars_1m_by_sym = extract_kp_candidates_and_1m(
        features_by_sym, btc_feat, funding_by_sym, start_ms, end_ms
    )
    print(f"  🎯 Total kandidat sinyal KINETIC PULSE V2 (P8): {len(cands)}")

    unique_keys = sorted({(c[1], c[2], c[3], c[4], c[5]) for c in KP_CONFIGS})
    print(f"  ⚙️ Prekomputasi eksekusi 1-menit untuk {len(unique_keys)} kombinasi exit...")
    cache = precompute_outcomes(cands, bars_1m_by_sym, funding_by_sym, unique_keys)

    report = build_report(cache, specs, start_ms, end_ms)
    print("\n" + report)
    summary_path = os.getenv("GITHUB_STEP_SUMMARY", "").strip()
    if summary_path:
        with open(summary_path, "a", encoding="utf-8") as f:
            f.write(report + "\n")


if __name__ == "__main__":
    main()
