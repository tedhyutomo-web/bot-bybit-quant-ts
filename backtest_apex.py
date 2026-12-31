import os
import time
import math
import json
import random
import urllib.parse
import urllib.request
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timezone

# ==============================================================================
# OPTIMASI PARAMETER 1-MENIT (730 HARI) KHUSUS F3 DREAM TEAM P6 (6 KOIN)
# ==============================================================================
# Modal: $60 | 3 Slot Bebas Arah | Alt Lot: $10 | Auto-WD Step: $10
# Pool P6: ETHUSDT, SOLUSDT, XRPUSDT, DOGEUSDT, BNBUSDT, AVAXUSDT
#
# Menguji 12 kombinasi terstruktur (M0–M11) di atas DATA 1-MENIT KRONOLOGIS KETAT
# (sekali tarik blok 1m, lalu seluruh 12 varian dihitung di memori < 5 detik):
#   - Jarak Layer : (0.8% / 1.6%) vs (1.0% / 2.0%)
#   - TP Avg L2/3 : 0.65% vs 0.80%
#   - Filter RSI  : 38/62 vs 35/65
#   - Veto ADX 4H : <= 30 vs <= 25
#
# Target: Mendorong PF asli resolusi 1-menit dari 1.11 naik >= 1.20 secara
# konsisten di Tahun 1 & Tahun 2, serta tetap tahan pada Stress S2 3x.
# ==============================================================================

BYBIT_BASE = os.getenv("BYBIT_API_BASE", "https://api.bybit.com").rstrip("/")
RELAY_SECRET = os.getenv("RELAY_SECRET", "").strip()
SCAN_DAYS = int(os.getenv("SCAN_DAYS", "730"))
MC_RUNS = int(os.getenv("MC_RUNS", "2000"))
MAX_WORKERS = int(os.getenv("MAX_WORKERS", "6"))

P6_SYMBOLS = ["ETHUSDT", "SOLUSDT", "XRPUSDT", "DOGEUSDT", "BNBUSDT", "AVAXUSDT"]
BLUECHIPS = {"ETHUSDT", "BTCUSDT"}

INIT_CAP = 60.0
WD_STEP = 10.0
MAX_SLOTS = 3
ALT_BASE_USD = 10.0
FEE_MAKER_SIDE = 0.0002
FEE_TAKER_SIDE = 0.00055
LEVERAGE_F3 = 100
DAILY_LOSS_KILL = 0.04
MIN_ORDER_USD = 5.0

# Grid 12 Varian: (Kode, Step2, Step3, TP_Avg, RSI_Long, RSI_Short, ADX4H_Max)
GRID_CONFIGS = [
    ("M0. Baseline (0.8/1.6 | TP 0.65 | RSI 38 | ADX<=30)", 0.008, 0.016, 0.0065, 38.0, 62.0, 30.0),
    ("M1. Step Lebar (1.0/2.0 | TP 0.65 | RSI 38 | ADX<=30)", 0.010, 0.020, 0.0065, 38.0, 62.0, 30.0),
    ("M2. Step Lebar+TP80 (1.0/2.0 | TP 0.80 | RSI 38 | ADX<=30)", 0.010, 0.020, 0.0080, 38.0, 62.0, 30.0),
    ("M3. TP80 Saja (0.8/1.6 | TP 0.80 | RSI 38 | ADX<=30)", 0.008, 0.016, 0.0080, 38.0, 62.0, 30.0),
    ("M4. RSI Ketat (0.8/1.6 | TP 0.65 | RSI 35 | ADX<=30)", 0.008, 0.016, 0.0065, 35.0, 65.0, 30.0),
    ("M5. ADX Ketat (0.8/1.6 | TP 0.65 | RSI 38 | ADX<=25)", 0.008, 0.016, 0.0065, 38.0, 62.0, 25.0),
    ("M6. Filter Ketat (0.8/1.6 | TP 0.65 | RSI 35 | ADX<=25)", 0.008, 0.016, 0.0065, 35.0, 65.0, 25.0),
    ("M7. Lebar+TP80+RSI35 (1.0/2.0 | TP 0.80 | RSI 35 | ADX<=30)", 0.010, 0.020, 0.0080, 35.0, 65.0, 30.0),
    ("M8. Lebar+TP80+ADX25 (1.0/2.0 | TP 0.80 | RSI 38 | ADX<=25)", 0.010, 0.020, 0.0080, 38.0, 62.0, 25.0),
    ("M9. Full Ketat+Lebar (1.0/2.0 | TP 0.80 | RSI 35 | ADX<=25)", 0.010, 0.020, 0.0080, 35.0, 65.0, 25.0),
    ("M10. Base+TP80+FullKetat (0.8/1.6 | TP 0.80 | RSI 35 | ADX<=25)", 0.008, 0.016, 0.0080, 35.0, 65.0, 25.0),
    ("M11. Lebar+TP65+FullKetat (1.0/2.0 | TP 0.65 | RSI 35 | ADX<=25)", 0.010, 0.020, 0.0065, 35.0, 65.0, 25.0),
]


def fmt_date(ts_ms):
    return datetime.fromtimestamp(ts_ms / 1000.0, tz=timezone.utc).strftime("%Y-%m-%d")


def round_step_floor(val, step):
    return val if step <= 0 else math.floor((val + 1e-12) / step) * step


def round_step_ceil(val, step):
    return val if step <= 0 else math.ceil((val - 1e-12) / step) * step


def count_funding_settlements(entry_ts_ms, exit_ts_ms):
    if exit_ts_ms <= entry_ts_ms:
        return 0
    eight_h = 8 * 3_600_000
    first_settle = ((entry_ts_ms // eight_h) + 1) * eight_h
    if first_settle > exit_ts_ms:
        return 0
    return int((exit_ts_ms - first_settle) // eight_h) + 1


def _headers():
    h = {"Accept": "application/json", "User-Agent": "ApexF3Opt1mP6/1.0"}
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


def fetch_15m_klines(symbol, start_ms, end_ms):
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
                all_rows[ts] = (ts, float(r[1]), float(r[2]), float(r[3]), float(r[4]))
            if oldest is None or ts < oldest:
                oldest = ts
        if oldest is None or oldest <= start_ms:
            break
        cur_end = oldest - 1
        time.sleep(0.025)
    rows = sorted(all_rows.values(), key=lambda x: x[0])
    return {
        "t": [x[0] for x in rows], "o": [x[1] for x in rows],
        "h": [x[2] for x in rows], "l": [x[3] for x in rows], "c": [x[4] for x in rows],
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
    time.sleep(0.03)
    return bars


def calc_ema_series(vals, period):
    n = len(vals)
    out = [None] * n
    if n < period:
        return out
    k = 2.0 / (period + 1.0)
    ema = sum(vals[:period]) / float(period)
    out[period - 1] = ema
    for i in range(period, n):
        ema = vals[i] * k + ema * (1.0 - k)
        out[i] = ema
    return out


def calc_rsi_series(closes, period=14):
    n = len(closes)
    out = [None] * n
    if n <= period:
        return out
    gains, losses = [], []
    for i in range(1, period + 1):
        d = closes[i] - closes[i - 1]
        gains.append(max(d, 0.0))
        losses.append(max(-d, 0.0))
    avg_g = sum(gains) / float(period)
    avg_l = sum(losses) / float(period)
    out[period] = 100.0 if avg_l == 0 else 100.0 - (100.0 / (1.0 + avg_g / avg_l))
    for i in range(period + 1, n):
        d = closes[i] - closes[i - 1]
        avg_g = (avg_g * (period - 1) + max(d, 0.0)) / float(period)
        avg_l = (avg_l * (period - 1) + max(-d, 0.0)) / float(period)
        out[i] = 100.0 if avg_l == 0 else 100.0 - (100.0 / (1.0 + avg_g / avg_l))
    return out


def calc_atr_series(h, l, c, period=14):
    n = len(c)
    out = [None] * n
    if n <= period:
        return out
    trs = [0.0] * n
    trs[0] = h[0] - l[0]
    for i in range(1, n):
        trs[i] = max(h[i] - l[i], abs(h[i] - c[i - 1]), abs(l[i] - c[i - 1]))
    atr = sum(trs[1:period + 1]) / float(period)
    out[period] = atr
    for i in range(period + 1, n):
        atr = (atr * (period - 1) + trs[i]) / float(period)
        out[i] = atr
    return out


def calc_adx_series(h, l, c, period=14):
    n = len(c)
    out = [None] * n
    if n < period * 2 + 1:
        return out
    tr = [0.0] * n
    pdm = [0.0] * n
    mdm = [0.0] * n
    for i in range(1, n):
        tr[i] = max(h[i] - l[i], abs(h[i] - c[i - 1]), abs(l[i] - c[i - 1]))
        up = h[i] - h[i - 1]
        dn = l[i - 1] - l[i]
        pdm[i] = up if (up > dn and up > 0) else 0.0
        mdm[i] = dn if (dn > up and dn > 0) else 0.0

    tr_s = sum(tr[1:period + 1])
    pdm_s = sum(pdm[1:period + 1])
    mdm_s = sum(mdm[1:period + 1])
    dx = [0.0] * n
    for i in range(period, n):
        if i > period:
            tr_s = tr_s - (tr_s / period) + tr[i]
            pdm_s = pdm_s - (pdm_s / period) + pdm[i]
            mdm_s = mdm_s - (mdm_s / period) + mdm[i]
        pdi = (100.0 * pdm_s / tr_s) if tr_s > 1e-12 else 0.0
        mdi = (100.0 * mdm_s / tr_s) if tr_s > 1e-12 else 0.0
        denom = pdi + mdi
        dx[i] = (100.0 * abs(pdi - mdi) / denom) if denom > 1e-12 else 0.0

    adx = sum(dx[period:period * 2]) / float(period)
    out[period * 2 - 1] = adx
    for i in range(period * 2, n):
        adx = (adx * (period - 1) + dx[i]) / float(period)
        out[i] = adx
    return out


def aggregate_htf_closed(kl_15m, tf_ms):
    t, h, l, c = kl_15m["t"], kl_15m["h"], kl_15m["l"], kl_15m["c"]
    htf_t, htf_h, htf_l, htf_c = [], [], [], []
    cur_b = None
    ch, cl, cc = None, None, None
    for i in range(len(t)):
        b = (t[i] // tf_ms) * tf_ms
        if cur_b is None:
            cur_b, ch, cl, cc = b, h[i], l[i], c[i]
        elif b != cur_b:
            htf_t.append(cur_b); htf_h.append(ch); htf_l.append(cl); htf_c.append(cc)
            cur_b, ch, cl, cc = b, h[i], l[i], c[i]
        else:
            if h[i] > ch:
                ch = h[i]
            if l[i] < cl:
                cl = l[i]
            cc = c[i]
    if cur_b is not None:
        htf_t.append(cur_b); htf_h.append(ch); htf_l.append(cl); htf_c.append(cc)

    ema20 = calc_ema_series(htf_c, 20)
    ema50 = calc_ema_series(htf_c, 50)
    adx14 = calc_adx_series(htf_h, htf_l, htf_c, 14)

    n = len(t)
    bias_out = [0] * n
    adx_out = [None] * n
    htf_idx = -1
    m_htf = len(htf_t)
    for i in range(n):
        cur_b = (t[i] // tf_ms) * tf_ms
        while (htf_idx + 1) < m_htf and htf_t[htf_idx + 1] < cur_b:
            htf_idx += 1
        if htf_idx >= 0:
            adx_out[i] = adx14[htf_idx]
            if htf_idx >= 50 and ema20[htf_idx] is not None and ema50[htf_idx] is not None:
                if htf_c[htf_idx] > ema20[htf_idx] and ema20[htf_idx] > ema50[htf_idx]:
                    bias_out[i] = 1
                elif htf_c[htf_idx] < ema20[htf_idx] and ema20[htf_idx] < ema50[htf_idx]:
                    bias_out[i] = -1
    return bias_out, adx_out


def prepare_symbol_features(kl):
    b1h, _ = aggregate_htf_closed(kl, 3_600_000)
    _, adx4h = aggregate_htf_closed(kl, 14_400_000)
    return {
        "t": kl["t"], "o": kl["o"], "h": kl["h"], "l": kl["l"], "c": kl["c"],
        "rsi14": calc_rsi_series(kl["c"], 14),
        "atr14": calc_atr_series(kl["h"], kl["l"], kl["c"], 14),
        "bias_1h": b1h, "adx_4h": adx4h,
    }


def is_liquid_session(ts_ms):
    dt = datetime.fromtimestamp(ts_ms / 1000.0, tz=timezone.utc)
    return (dt.weekday() < 5) and (7 <= dt.hour < 16)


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


def collect_superset_candidates_and_1m(features_by_sym, start_ms, end_ms, custom_1m_map=None):
    """Kumpulkan superset kandidat (RSI 38/62, ADX<=30) lalu tarik blok 1m SEKALI saja."""
    cands_by_sym = {}
    all_blocks = []
    for sym, f in features_by_sym.items():
        t, rsi14, atr14, c = f["t"], f["rsi14"], f["atr14"], f["c"]
        b1h, adx4h = f["bias_1h"], f["adx_4h"]
        cands, wins = [], []
        for i in range(120, len(t) - 40):
            if t[i] < start_ms - 86_400_000 or t[i] > end_ms:
                continue
            if not is_liquid_session(t[i]) or rsi14[i] is None or atr14[i] is None:
                continue
            adx_val = adx4h[i] if adx4h[i] is not None else 0.0
            if adx_val > 30.0:
                continue
            direction = None
            if rsi14[i] <= 38.0 and b1h[i] >= 0:
                direction = "LONG"
            elif rsi14[i] >= 62.0 and b1h[i] <= 0:
                direction = "SHORT"
            if not direction:
                continue
            sig_close_ms = t[i] + 900_000
            cands.append((sig_close_ms, c[i], atr14[i], rsi14[i], adx_val, direction))
            wins.append((sig_close_ms, sig_close_ms + 515 * 60_000))
        cands_by_sym[sym] = cands
        for bs, be in merge_1m_windows(wins):
            all_blocks.append((sym, bs, be))

    bars_1m_by_sym = {sym: {} for sym in features_by_sym}
    if custom_1m_map is not None:
        bars_1m_by_sym = custom_1m_map
    else:
        print(f"  ⏱️ Tarik sekali {len(all_blocks)} blok 1-menit untuk 6 koin P6 ({MAX_WORKERS} worker)...")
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
    return cands_by_sym, bars_1m_by_sym


def simulate_m4_safe_1m(sym, sig_close_ms, c15_val, atr15_val, direction, bars_1m,
                        step2=0.008, step3=0.016, tp_avg_pct=0.0065):
    is_long = (direction == "LONG")
    limit_px = (c15_val - 0.12 * atr15_val) if is_long else (c15_val + 0.12 * atr15_val)

    entry_ts, p1 = None, None
    for m in range(30):
        ts = sig_close_ms + m * 60_000
        bar = bars_1m.get(ts)
        if not bar:
            continue
        op, hi, lo, cl = bar
        if is_long and op >= limit_px and lo < limit_px:
            entry_ts, p1 = ts, limit_px
            break
        if (not is_long) and op <= limit_px and hi > limit_px:
            entry_ts, p1 = ts, limit_px
            break
    if entry_ts is None:
        return None

    layer_mults = [1.0, 2.0, 3.0]
    layer_pxs = [
        p1,
        p1 * (1.0 - step2) if is_long else p1 * (1.0 + step2),
        p1 * (1.0 - step3) if is_long else p1 * (1.0 + step3),
    ]
    sl_px = layer_pxs[-1] * (1.0 - 0.015) if is_long else layer_pxs[-1] * (1.0 + 0.015)

    filled_layers = 1
    tot_units = layer_mults[0]
    tot_cost = layer_mults[0] * p1
    max_hold_min = 480
    exit_ts = entry_ts + max_hold_min * 60_000
    last_close = p1
    exit_px = p1
    exit_fee, exit_is_taker, is_sl_hit, outcome = FEE_TAKER_SIDE, 1.0, False, "TIME_8H"

    for m in range(1, max_hold_min + 1):
        ts = entry_ts + m * 60_000
        bar = bars_1m.get(ts)
        if not bar:
            continue
        op, hi, lo, cl = bar
        last_close = cl

        hit_sl = (lo <= sl_px) if is_long else (hi >= sl_px)
        if hit_sl:
            while filled_layers < len(layer_mults):
                nxt_px = layer_pxs[filled_layers]
                u = layer_mults[filled_layers]
                tot_units += u
                tot_cost += u * nxt_px
                filled_layers += 1
            exit_ts, exit_px = ts, sl_px
            exit_fee, exit_is_taker, is_sl_hit, outcome = FEE_TAKER_SIDE, 1.0, True, "SL"
            break

        added_this_min = False
        while filled_layers < len(layer_mults):
            nxt_px = layer_pxs[filled_layers]
            if (lo <= nxt_px) if is_long else (hi >= nxt_px):
                u = layer_mults[filled_layers]
                tot_units += u
                tot_cost += u * nxt_px
                filled_layers += 1
                added_this_min = True
            else:
                break

        if not added_this_min:
            avg_entry = tot_cost / tot_units
            cur_tp_pct = 0.012 if filled_layers == 1 else tp_avg_pct
            tp_px = avg_entry * (1.0 + cur_tp_pct) if is_long else avg_entry * (1.0 - cur_tp_pct)
            hit_tp = (hi >= tp_px) if is_long else (lo <= tp_px)
            if hit_tp:
                exit_ts, exit_px = ts, tp_px
                exit_fee, exit_is_taker, outcome = FEE_MAKER_SIDE, 0.0, f"TP_L{filled_layers}"
                break
    else:
        exit_px = last_close

    avg_entry = tot_cost / tot_units
    gross_pct = ((exit_px - avg_entry) / avg_entry) if is_long else ((avg_entry - exit_px) / avg_entry)
    return {
        "sym": sym, "dir": direction,
        "entry_ts": entry_ts, "exit_ts": exit_ts,
        "entry_px": avg_entry, "gross_pct": gross_pct,
        "base_fee_rt": FEE_MAKER_SIDE + exit_fee,
        "taker_sides": exit_is_taker, "size_mult": tot_units,
        "is_sl_hit": is_sl_hit, "outcome": outcome,
        "fund_events": count_funding_settlements(entry_ts, exit_ts),
    }


def build_variant_signals(cands_by_sym, bars_1m_by_sym, step2, step3, tp_avg_pct, rsi_l, rsi_s, adx_max):
    merged = []
    for sym, cands in cands_by_sym.items():
        b1m = bars_1m_by_sym.get(sym, {})
        cd = 0
        for sig_close_ms, c15_val, atr15_val, rsi_val, adx_val, direction in cands:
            if sig_close_ms < cd or adx_val > adx_max:
                continue
            if direction == "LONG" and rsi_val > rsi_l:
                continue
            if direction == "SHORT" and rsi_val < rsi_s:
                continue
            out = simulate_m4_safe_1m(sym, sig_close_ms, c15_val, atr15_val, direction, b1m, step2, step3, tp_avg_pct)
            if out:
                merged.append(out)
                cd = out["exit_ts"]
    merged.sort(key=lambda x: x["entry_ts"])
    return merged


def run_sim(signals, specs, start_ms, end_ms, funding_per_8h=0.0001,
            slippage_taker=0.0002, use_vault_wd=False):
    eq, peak, max_dd = INIT_CAP, INIT_CAP, 0.0
    vault = 0.0
    trades_log, ret_fracs = [], []
    day_pnl, day_sl_count, day_start_eq = {}, {}, {}
    active_exits = []
    outcomes = {"TP_L1": 0, "TP_L2": 0, "TP_L3": 0, "SL": 0, "TIME_8H": 0}

    for sig in signals:
        ts = sig["entry_ts"]
        if ts < start_ms or ts > end_ms:
            continue
        if eq < 1.5:
            break

        active_exits = [ex for ex in active_exits if ex > ts]
        if len(active_exits) >= MAX_SLOTS:
            continue

        day_key = fmt_date(ts)
        if day_key not in day_start_eq:
            day_start_eq[day_key] = eq
            day_pnl[day_key] = 0.0
            day_sl_count[day_key] = 0
        if day_pnl[day_key] <= -(day_start_eq[day_key] * DAILY_LOSS_KILL):
            continue

        sym = sig["sym"]
        sp = specs.get(sym, {"min_qty": 0.001, "qty_step": 0.001, "min_notional": MIN_ORDER_USD, "max_lev": 50})
        px = sig["entry_px"]
        if sym in BLUECHIPS:
            base_qty = max(sp["min_qty"], round_step_ceil(sp["min_notional"] / px, sp["qty_step"]))
        else:
            target_notional = max(sp["min_notional"], ALT_BASE_USD)
            base_qty = max(sp["min_qty"], round_step_ceil(target_notional / px, sp["qty_step"]))

        total_qty = round_step_floor(base_qty * sig["size_mult"], sp["qty_step"])
        notional = total_qty * px
        eff_lev = min(LEVERAGE_F3, sp["max_lev"])
        if notional / float(eff_lev) > eq * 0.85:
            continue

        fee_cost_pct = sig["base_fee_rt"] + (sig["taker_sides"] * slippage_taker)
        fund_cost_usd = notional * funding_per_8h * sig["fund_events"]

        raw_pnl = (notional * sig["gross_pct"]) - (notional * fee_cost_pct) - fund_cost_usd
        pnl_usd = max(-eq * 0.95, raw_pnl)

        eq_before = max(0.01, eq)
        eq = max(0.01, eq + pnl_usd)
        ret_fracs.append(max(-0.95, pnl_usd / eq_before))
        day_pnl[day_key] += pnl_usd
        if sig.get("is_sl_hit") and pnl_usd < 0:
            day_sl_count[day_key] += 1
        active_exits.append(sig["exit_ts"])

        if use_vault_wd:
            while eq >= (INIT_CAP + WD_STEP):
                eq -= WD_STEP
                vault += WD_STEP
                peak = min(peak, eq)

        peak = max(peak, eq)
        max_dd = max(max_dd, (peak - eq) / peak * 100.0)
        trades_log.append(pnl_usd)
        oc = sig.get("outcome", "TIME_8H")
        if oc in outcomes:
            outcomes[oc] += 1

    tot = len(trades_log)
    wins = [x for x in trades_log if x > 0]
    losses = [x for x in trades_log if x <= 0]
    wr = (len(wins) / tot * 100.0) if tot > 0 else 0.0
    gw, gl = sum(wins), abs(sum(losses))
    pf = (gw / gl) if gl > 0 else (99.0 if gw > 0 else 0.0)
    wealth = eq + vault
    growth = (wealth - INIT_CAP) / INIT_CAP * 100.0
    days_span = max(1.0, (end_ms - start_ms) / 86_400_000.0)
    worst_day_pct = min(((dp / day_start_eq[dk]) * 100.0 for dk, dp in day_pnl.items() if day_start_eq[dk] > 0), default=0.0)

    return {
        "tot": tot, "trd_day": tot / days_span, "wr": wr, "pf": pf,
        "max_dd": max_dd, "eq": eq, "vault": vault, "wealth": wealth,
        "growth": growth, "ret_fracs": ret_fracs, "worst_day_pct": worst_day_pct,
        "outcomes": outcomes,
    }


def run_mc(ret_fracs, n_runs=2000, seed=42):
    if not ret_fracs:
        return {"bt_prob": 0.0, "sh_dd50": 0.0}
    rng = random.Random(seed)
    sh_dds = []
    for _ in range(n_runs):
        seq = ret_fracs[:]
        rng.shuffle(seq)
        eq, pk, mdd = INIT_CAP, INIT_CAP, 0.0
        for r in seq:
            eq = max(0.01, eq * (1.0 + r))
            if eq > pk:
                pk = eq
            mdd = max(mdd, (pk - eq) / pk * 100.0)
        sh_dds.append(mdd)
    k_half = max(1, len(ret_fracs) // 2)
    bt_pos = 0
    for _ in range(n_runs):
        eq = INIT_CAP
        for r in rng.choices(ret_fracs, k=k_half):
            eq = max(0.01, eq * (1.0 + r))
        if eq > INIT_CAP:
            bt_pos += 1
    return {
        "bt_prob": bt_pos / float(n_runs) * 100.0,
        "sh_dd50": sum(1 for d in sh_dds if d >= 50.0) / float(n_runs) * 100.0,
    }


def eval_variant(label, signals, specs, start_ms, mid_ms, end_ms, f_rate=0.0001, slip=0.0002):
    day_ms = 86_400_000
    n_m = max(1, int((end_ms - start_ms) // (30 * day_ms)))
    roll_win = 90 if SCAN_DAYS >= 365 else 60
    span_roll = max(1, (end_ms - roll_win * day_ms) - start_ms)

    y1 = run_sim(signals, specs, start_ms, mid_ms, f_rate, slip, False)
    y2 = run_sim(signals, specs, mid_ms, end_ms, f_rate, slip, False)
    r = run_sim(signals, specs, start_ms, end_ms, f_rate, slip, False)
    rw = run_sim(signals, specs, start_ms, end_ms, f_rate, slip, True)

    wf_pos = sum(
        1 for m in range(n_m)
        if run_sim(signals, specs, start_ms + m * 30 * day_ms, min(end_ms, start_ms + (m + 1) * 30 * day_ms), f_rate, slip)["growth"] > 0
    )
    r_gs, r_dds = [], []
    for k in range(12):
        rs = start_ms + int(span_roll * k / 11.0)
        rr = run_sim(signals, specs, rs, min(end_ms, rs + roll_win * day_ms), f_rate, slip)
        r_gs.append(rr["growth"])
        r_dds.append(rr["max_dd"])
    r_pos = sum(1 for g in r_gs if g > 0)
    r_wdd = max(r_dds) if r_dds else 0.0
    mc = run_mc(r["ret_fracs"], MC_RUNS)

    both_pos = (y1["growth"] > 0 and y2["growth"] > 0)
    if both_pos and r["pf"] >= 1.20 and mc["bt_prob"] >= 85.0 and mc["sh_dd50"] <= 2.0 and r["max_dd"] <= 35.0:
        verdict = "🏆 **GO+**"
    elif both_pos and r["pf"] >= 1.15 and mc["bt_prob"] >= 80.0 and mc["sh_dd50"] <= 5.0 and r["max_dd"] <= 40.0:
        verdict = "✅ **GO**"
    elif r["growth"] > 0 and r["pf"] >= 1.05:
        verdict = "⚠️ **RISKY**"
    else:
        verdict = "❌ **NO-GO**"

    row = (
        f"| **{label}** | `{y1['growth']:+.1f}%` / `{y2['growth']:+.1f}%` | "
        f"**${r['eq']:.2f} (`{r['growth']:+.1f}%`)** | "
        f"WD `${rw['vault']:.0f}` → **${rw['wealth']:.2f} (`{rw['growth']:+.1f}%`)** | "
        f"{r['tot']} (`{r['trd_day']:.2f}/hr`) | "
        f"**{r['wr']:.1f}%** / **PF {r['pf']:.2f}** / `-{r['max_dd']:.1f}%` | "
        f"`{r['worst_day_pct']:+.1f}%` | `{wf_pos}/{n_m}` | `{r_pos}/12` / `-{r_wdd:.1f}%` | "
        f"`{mc['bt_prob']:.1f}%` / `{mc['sh_dd50']:.1f}%` | {verdict} |"
    )
    score = (r["pf"] * 100.0) + (15.0 if both_pos else -30.0) - (r["max_dd"] * 0.5) - (mc["sh_dd50"] * 2.0)
    return row, r, mc, score


def fmt_dist(name, oc):
    tot = max(1, sum(oc.values()))
    return (
        f"- **{name}** (`{tot}` trd): "
        f"`TP L1`: **{oc['TP_L1']}** (`{oc['TP_L1']/tot*100:.1f}%`) | "
        f"`TP L2`: **{oc['TP_L2']}** (`{oc['TP_L2']/tot*100:.1f}%`) | "
        f"`TP L3`: **{oc['TP_L3']}** (`{oc['TP_L3']/tot*100:.1f}%`) | "
        f"`Hard SL`: **{oc['SL']}** (`{oc['SL']/tot*100:.1f}%`) | "
        f"`Time-Exit 8J`: **{oc['TIME_8H']}** (`{oc['TIME_8H']/tot*100:.1f}%`)"
    )


def build_report(cands_by_sym, bars_1m_by_sym, specs, start_ms, end_ms):
    mid_ms = start_ms + (end_ms - start_ms) // 2
    hdr = (
        "| Varian Parameter 1-Menit (P6, $60, 3S, Alt $10) | Thn 1 / Thn 2 | Compound (`Growth`) | "
        "Auto-WD (`WD / Wealth`) | Trd (`Trd/Hr`) | WR / PF / MaxDD | Worst Day | WF 30H | "
        "Roll 12x90H (`Pos / WorstDD`) | MC 2000x (`Prob / DD>=50%`) | Verdict |"
    )
    sep = "| :--- | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :---: |"

    lines = [
        f"## 🎯 OPTIMASI 1-MENIT {SCAN_DAYS} HARI — F3 DREAM TEAM `P6` (`$60`, 3 SLOT, ALT `$10`)",
        f"- **Rentang Data:** `{fmt_date(start_ms)}` s/d `{fmt_date(end_ms)}` | **Koin P6:** `{', '.join(P6_SYMBOLS)}`",
        f"- **Aturan 1m Ketat:** Anti-Phantom TP (TP avg baru aktif menit m+1) & SL Menang Jika Bentrok",
        "",
        "### 🧪 BAGIAN 1: Grid 12 Varian pada S1 Realistis (Fund `0.01%/8j`, Slip `0.02%`)",
        hdr, sep,
    ]

    evaluated = []
    for cfg in GRID_CONFIGS:
        lbl, s2, s3, tp_avg, rl, rs, adx_m = cfg
        sigs = build_variant_signals(cands_by_sym, bars_1m_by_sym, s2, s3, tp_avg, rl, rs, adx_m)
        row, r, mc, sc = eval_variant(lbl, sigs, specs, start_ms, mid_ms, end_ms, 0.0001, 0.0002)
        lines.append(row)
        evaluated.append((sc, lbl, sigs, r))

    # Top-3 (berdasarkan skor kualitas PF + konsistensi 2 tahun + DD rendah) diuji di Stress S2 3x
    top3 = sorted(evaluated, key=lambda x: x[0], reverse=True)[:3]
    lines.extend([
        "",
        "### 🔥 BAGIAN 2: Stress-Test S2 3x (Fund `0.03%/8j`, Slip `0.05%`) — Top-3 Pemenang 1-Menit",
        hdr, sep,
    ])
    for _, lbl, sigs, _ in top3:
        row_s2, _, _, _ = eval_variant(f"[S2 3x] {lbl}", sigs, specs, start_ms, mid_ms, end_ms, 0.0003, 0.0005)
        lines.append(row_s2)

    lines.extend([
        "",
        "### 📊 BAGIAN 3: Pergeseran Distribusi Lapisan (`Baseline M0` vs `Juara #1`)",
        fmt_dist(evaluated[0][1], evaluated[0][3]["outcomes"]),
        fmt_dist(f"JUARA #1 — {top3[0][1]}", top3[0][3]["outcomes"]),
    ])
    return "\n".join(lines)


def main():
    end_ms = int(time.time() * 1000)
    start_ms = end_ms - SCAN_DAYS * 86_400_000
    warmup_start_ms = start_ms - 14 * 86_400_000

    print(f"🎯 OPTIMASI 1-MENIT {SCAN_DAYS} HARI — F3 P6 (12 VARIAN)...")
    specs = fetch_specs(P6_SYMBOLS)
    features_by_sym = {}
    for idx, sym in enumerate(P6_SYMBOLS, 1):
        print(f"  ⬇️ Fetch 15m Kline {SCAN_DAYS}H [{idx}/{len(P6_SYMBOLS)}]: {sym}...")
        kl = fetch_15m_klines(sym, warmup_start_ms, end_ms)
        if len(kl["t"]) >= 1000:
            features_by_sym[sym] = prepare_symbol_features(kl)

    cands_by_sym, bars_1m_by_sym = collect_superset_candidates_and_1m(features_by_sym, start_ms, end_ms)
    report = build_report(cands_by_sym, bars_1m_by_sym, specs, start_ms, end_ms)
    print("\n" + report)
    summary_path = os.getenv("GITHUB_STEP_SUMMARY", "").strip()
    if summary_path:
        with open(summary_path, "a", encoding="utf-8") as f:
            f.write(report + "\n")


if __name__ == "__main__":
    main()
