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
# UJI 3 TUAS PENINGKATAN 1-MENIT (730 HARI) — F3 M5-G8 (P6, $60, 4 SLOT, ALT $25)
# ==============================================================================
# Menguji 3 tuas struktural di atas pemenang M5-G8 secara kronologis 1-menit:
#   1. Perpanjangan Sesi : 07:00-16:00 UTC (Baseline) vs 07:00-20:00 UTC (Full NY)
#   2. Manajemen Exit    : Time-Exit 8J vs Time-Exit 12J vs Soft BE-6J (+0.15%)
#   3. Manajemen Modal   : Auto-WD 100% (Fixed $60) vs Hybrid Auto-Compound 50/50
#                          (tiap profit $10 -> $5 WD ke Vault, $5 tambah modal kerja
#                           & scale lot proporsional hingga cap aman 3.0x)
#
# Aturan 1m Ketat:
#   - Anti-Phantom TP (TP avg baru aktif menit m+1 setelah layer baru terisi)
#   - Worst-Case SL (jika SL dan TP/Layer kena di menit yang sama, SL menang)
#   - Realisme Soft BE-6J: jika open menit ke-360 sudah melewati target BE,
#     eksekusi dihitung Taker di harga open (bukan limit khayalan).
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
MAX_SLOTS = 4
ALT_BASE_USD = 25.0
HYBRID_SCALE_CAP = 3.0  # Batas aman maksimal scaling lot (3x = Alt $75 L1)

FEE_MAKER_SIDE = 0.0002
FEE_TAKER_SIDE = 0.00055
LEVERAGE_F3 = 100
DAILY_LOSS_KILL = 0.04
MIN_ORDER_USD = 5.0

# Parameter Final M5
ADX_4H_MAX = 25.0
RSI_LONG = 38.0
RSI_SHORT = 62.0
STEP2 = 0.008
STEP3 = 0.016
TP_AVG_PCT = 0.0065
SOFT_BE_TP_PCT = 0.0015  # +0.15% di atas avg_entry (tutup fee + funding, tetap hijau)

# (label, sess_end_utc, max_hold_min, soft_be_min, cap_mode)
# cap_mode: "wd100" (Auto-WD 100% tiap $10) | "hybrid50" ($5 WD + $5 compound & scale lot)
BOOST_CONFIGS = [
    ("B0. Baseline M5-G8 (07-16 · Exit 8J · WD 100%)", 16, 480, None, "wd100"),
    ("B1. Sesi 07-20 (Exit 8J · WD 100%)", 20, 480, None, "wd100"),
    ("B2. Time-Exit 12J (07-16 · Exit 12J · WD 100%)", 16, 720, None, "wd100"),
    ("B3. Soft BE-6J / Max 8J (07-16 · WD 100%)", 16, 480, 360, "wd100"),
    ("B4. Soft BE-6J / Max 12J (07-16 · WD 100%)", 16, 720, 360, "wd100"),
    ("B5. Hybrid 50/50 (07-16 · Exit 8J · Comp 50/50)", 16, 480, None, "hybrid50"),
    ("B6. Sesi 07-20 + Exit 12J (WD 100%)", 20, 720, None, "wd100"),
    ("B7. Sesi 07-20 + Soft BE-6J / Max 8J (WD 100%)", 20, 480, 360, "wd100"),
    ("B8. Sesi 07-20 + Soft BE-6J / Max 12J (WD 100%)", 20, 720, 360, "wd100"),
    ("B9. Sesi 07-20 + Exit 8J + Hybrid 50/50", 20, 480, None, "hybrid50"),
    ("B10. Sesi 07-16 + Soft BE-6J/12J + Hybrid 50/50", 16, 720, 360, "hybrid50"),
    ("B11. Sesi 07-20 + Soft BE-6J/12J + Hybrid 50/50", 20, 720, 360, "hybrid50"),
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
    h = {"Accept": "application/json", "User-Agent": "ApexF3M5G8Boost1m/1.0"}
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


def is_in_session(ts_ms, sess_end_utc):
    dt = datetime.fromtimestamp(ts_ms / 1000.0, tz=timezone.utc)
    return (dt.weekday() < 5) and (7 <= dt.hour < sess_end_utc)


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


def fetch_superset_1m_and_cands(features_by_sym, start_ms, end_ms, custom_1m_map=None):
    """Tarik semua kandidat sesi terluas (07:00-20:00 UTC) dan jendela 1m hingga 12 jam (755 mnt) SEKALI saja."""
    cands_by_sym = {}
    all_blocks = []
    for sym, f in features_by_sym.items():
        t, rsi14, atr14, c = f["t"], f["rsi14"], f["atr14"], f["c"]
        b1h, adx4h = f["bias_1h"], f["adx_4h"]
        cands, wins = [], []
        for i in range(120, len(t) - 55):
            if t[i] < start_ms - 86_400_000 or t[i] > end_ms:
                continue
            if not is_in_session(t[i], 20) or rsi14[i] is None or atr14[i] is None:
                continue
            if adx4h[i] is not None and adx4h[i] > ADX_4H_MAX:
                continue
            direction = None
            if rsi14[i] <= RSI_LONG and b1h[i] >= 0:
                direction = "LONG"
            elif rsi14[i] >= RSI_SHORT and b1h[i] <= 0:
                direction = "SHORT"
            if not direction:
                continue
            dt_hour = datetime.fromtimestamp(t[i] / 1000.0, tz=timezone.utc).hour
            sig_close_ms = t[i] + 900_000
            cands.append((sig_close_ms, dt_hour, c[i], atr14[i], direction))
            # 30 mnt entry + 720 mnt hold (12 jam) + 5 mnt buffer = 755 mnt
            wins.append((sig_close_ms, sig_close_ms + 755 * 60_000))
        cands_by_sym[sym] = cands
        for bs, be in merge_1m_windows(wins):
            all_blocks.append((sym, bs, be))

    bars_1m_by_sym = {sym: {} for sym in features_by_sym}
    if custom_1m_map is not None:
        bars_1m_by_sym = custom_1m_map
    else:
        print(f"  ⏱️ Tarik superset {len(all_blocks)} blok 1-menit (07-20 UTC, hold s/d 12J, {MAX_WORKERS} worker)...")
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
                if done % 300 == 0 or done == len(all_blocks):
                    print(f"     ... progres 1m: {done}/{len(all_blocks)} blok selesai")

    return cands_by_sym, bars_1m_by_sym


def simulate_trade_1m(sym, sig_close_ms, c15_val, atr15_val, direction, bars_1m,
                      max_hold_min=480, soft_be_min=None):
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
        p1 * (1.0 - STEP2) if is_long else p1 * (1.0 + STEP2),
        p1 * (1.0 - STEP3) if is_long else p1 * (1.0 + STEP3),
    ]
    sl_px = layer_pxs[-1] * (1.0 - 0.015) if is_long else layer_pxs[-1] * (1.0 + 0.015)

    filled_layers = 1
    tot_units = layer_mults[0]
    tot_cost = layer_mults[0] * p1
    exit_ts = entry_ts + max_hold_min * 60_000
    last_close = p1
    exit_px = p1
    exit_fee, exit_is_taker, is_sl_hit = FEE_TAKER_SIDE, 1.0, False
    exit_type = "TIME_EXIT"

    for m in range(1, max_hold_min + 1):
        ts = entry_ts + m * 60_000
        bar = bars_1m.get(ts)
        if not bar:
            continue
        op, hi, lo, cl = bar
        last_close = cl

        # 1. Worst-Case SL selalu dicek duluan
        hit_sl = (lo <= sl_px) if is_long else (hi >= sl_px)
        if hit_sl:
            while filled_layers < len(layer_mults):
                nxt_px = layer_pxs[filled_layers]
                u = layer_mults[filled_layers]
                tot_units += u
                tot_cost += u * nxt_px
                filled_layers += 1
            exit_ts, exit_px = ts, sl_px
            exit_fee, exit_is_taker, is_sl_hit = FEE_TAKER_SIDE, 1.0, True
            exit_type = "SL"
            break

        # 2. Layer baru (Anti-Phantom TP: jika layer baru terisi, TP baru aktif menit m+1)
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

        # 3. Cek TP Normal atau Soft BE-6J
        if not added_this_min:
            avg_entry = tot_cost / tot_units
            in_soft_be = (soft_be_min is not None and m >= soft_be_min)
            if in_soft_be:
                tp_px = avg_entry * (1.0 + SOFT_BE_TP_PCT) if is_long else avg_entry * (1.0 - SOFT_BE_TP_PCT)
                # Realisme: jika harga open sudah melewati target BE saat TP digeser, isi sebagai Taker di open
                if is_long:
                    if op >= tp_px:
                        exit_ts, exit_px = ts, op
                        exit_fee, exit_is_taker = FEE_TAKER_SIDE, 1.0
                        exit_type = "SOFT_BE"
                        break
                    if hi >= tp_px:
                        exit_ts, exit_px = ts, tp_px
                        exit_fee, exit_is_taker = FEE_MAKER_SIDE, 0.0
                        exit_type = "SOFT_BE"
                        break
                else:
                    if op <= tp_px:
                        exit_ts, exit_px = ts, op
                        exit_fee, exit_is_taker = FEE_TAKER_SIDE, 1.0
                        exit_type = "SOFT_BE"
                        break
                    if lo <= tp_px:
                        exit_ts, exit_px = ts, tp_px
                        exit_fee, exit_is_taker = FEE_MAKER_SIDE, 0.0
                        exit_type = "SOFT_BE"
                        break
            else:
                cur_tp_pct = 0.012 if filled_layers == 1 else TP_AVG_PCT
                tp_px = avg_entry * (1.0 + cur_tp_pct) if is_long else avg_entry * (1.0 - cur_tp_pct)
                hit_tp = (hi >= tp_px) if is_long else (lo <= tp_px)
                if hit_tp:
                    exit_ts, exit_px = ts, tp_px
                    exit_fee, exit_is_taker = FEE_MAKER_SIDE, 0.0
                    exit_type = f"TP_L{filled_layers}"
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
        "is_sl_hit": is_sl_hit, "exit_type": exit_type,
        "fund_events": count_funding_settlements(entry_ts, exit_ts),
    }


def build_signals_for_profile(cands_by_sym, bars_1m_by_sym, sess_end_utc, max_hold_min, soft_be_min):
    merged = []
    for sym, cands in cands_by_sym.items():
        b1m = bars_1m_by_sym.get(sym, {})
        cd = 0
        for sig_close_ms, dt_hour, c15_val, atr15_val, direction in cands:
            if dt_hour >= sess_end_utc:
                continue
            if sig_close_ms < cd:
                continue
            out = simulate_trade_1m(
                sym, sig_close_ms, c15_val, atr15_val, direction, b1m,
                max_hold_min=max_hold_min, soft_be_min=soft_be_min,
            )
            if out:
                merged.append(out)
                cd = out["exit_ts"]
    merged.sort(key=lambda x: x["entry_ts"])
    return merged


def run_sim(signals, specs, start_ms, end_ms, cap_mode="wd100",
            funding_per_8h=0.0001, slippage_taker=0.0002):
    eq, peak, max_dd = INIT_CAP, INIT_CAP, 0.0
    base_cap = INIT_CAP
    vault = 0.0
    trades_log, ret_fracs = [], []
    exit_counts = {"TP_L1": 0, "TP_L2": 0, "TP_L3": 0, "SOFT_BE": 0, "SL": 0, "TIME_EXIT": 0}
    day_pnl, day_start_eq = {}, {}
    active_exits = []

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
        if day_pnl[day_key] <= -(day_start_eq[day_key] * DAILY_LOSS_KILL):
            continue

        # Scaling lot khusus Hybrid 50/50 mengikuti pertumbuhan base_cap (dibatasi cap aman)
        scale = 1.0
        if cap_mode == "hybrid50":
            scale = min(HYBRID_SCALE_CAP, max(1.0, base_cap / INIT_CAP))

        sym = sig["sym"]
        sp = specs.get(sym, {"min_qty": 0.001, "qty_step": 0.001, "min_notional": MIN_ORDER_USD, "max_lev": 50})
        px = sig["entry_px"]
        if sym in BLUECHIPS:
            raw_blue_qty = sp["min_qty"] * scale
            base_qty = max(sp["min_qty"], round_step_floor(raw_blue_qty, sp["qty_step"]))
            if base_qty * px < sp["min_notional"]:
                base_qty = max(sp["min_qty"], round_step_ceil(sp["min_notional"] / px, sp["qty_step"]))
        else:
            target_notional = max(sp["min_notional"], ALT_BASE_USD * scale)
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
        active_exits.append(sig["exit_ts"])

        et = sig.get("exit_type", "TIME_EXIT")
        exit_counts[et] = exit_counts.get(et, 0) + 1

        if cap_mode == "wd100":
            while eq >= (INIT_CAP + WD_STEP):
                eq -= WD_STEP
                vault += WD_STEP
                peak = min(peak, eq)
        elif cap_mode == "hybrid50":
            while eq >= (base_cap + WD_STEP):
                half = WD_STEP * 0.5
                eq -= half
                vault += half
                base_cap += half
                peak = min(peak, eq)

        peak = max(peak, eq)
        max_dd = max(max_dd, (peak - eq) / peak * 100.0)
        trades_log.append(pnl_usd)

    tot = len(trades_log)
    wins = [x for x in trades_log if x > 0]
    losses = [x for x in trades_log if x <= 0]
    wr = (len(wins) / tot * 100.0) if tot > 0 else 0.0
    gw, gl = sum(wins), abs(sum(losses))
    pf = (gw / gl) if gl > 0 else (99.0 if gw > 0 else 0.0)
    wealth = eq + vault
    growth = (wealth - INIT_CAP) / INIT_CAP * 100.0
    months = max(1.0, (end_ms - start_ms) / (30.4375 * 86_400_000.0))
    worst_day_pct = min(((dp / day_start_eq[dk]) * 100.0 for dk, dp in day_pnl.items() if day_start_eq[dk] > 0), default=0.0)

    return {
        "tot": tot, "wr": wr, "pf": pf, "max_dd": max_dd,
        "eq": eq, "base_cap": base_cap, "vault": vault, "wealth": wealth, "growth": growth,
        "avg_usd_mo": (wealth - INIT_CAP) / months,
        "wd_per_yr": vault / max(0.5, months / 12.0),
        "ret_fracs": ret_fracs, "worst_day_pct": worst_day_pct,
        "exit_counts": exit_counts,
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


def eval_boost_row(label, signals, specs, start_ms, mid_ms, end_ms, cap_mode, f_rate=0.0001, slip=0.0002):
    day_ms = 86_400_000
    roll_win = 90 if SCAN_DAYS >= 365 else 60
    span_roll = max(1, (end_ms - roll_win * day_ms) - start_ms)

    y1 = run_sim(signals, specs, start_ms, mid_ms, cap_mode, f_rate, slip)
    y2 = run_sim(signals, specs, mid_ms, end_ms, cap_mode, f_rate, slip)
    r = run_sim(signals, specs, start_ms, end_ms, cap_mode, f_rate, slip)

    r_gs, r_dds = [], []
    for k in range(12):
        rs = start_ms + int(span_roll * k / 11.0)
        rr = run_sim(signals, specs, rs, min(end_ms, rs + roll_win * day_ms), cap_mode, f_rate, slip)
        r_gs.append(rr["growth"])
        r_dds.append(rr["max_dd"])
    r_pos = sum(1 for g in r_gs if g > 0)
    r_wdd = max(r_dds) if r_dds else 0.0
    mc = run_mc(r["ret_fracs"], MC_RUNS)

    both_pos = (y1["growth"] > 0 and y2["growth"] > 0)
    is_go = both_pos and r["pf"] >= 1.15 and mc["bt_prob"] >= 85.0 and mc["sh_dd50"] < 5.0 and r["max_dd"] <= 40.0
    if is_go:
        verdict = "✅ **GO**"
    elif both_pos and r["pf"] >= 1.10 and mc["sh_dd50"] < 10.0:
        verdict = "⚠️ **BATAS**"
    else:
        verdict = "❌ **NO-GO**"

    days = max(1.0, (end_ms - start_ms) / 86_400_000.0)
    trd_day = r["tot"] / days
    cap_tag = f"Cap `${r['base_cap']:.0f}`" if cap_mode == "hybrid50" else "Cap `$60`"

    row = (
        f"| **{label}** | `{y1['growth']:+.1f}%` / `{y2['growth']:+.1f}%` | "
        f"**`${r['avg_usd_mo']:+.2f}/bln`** (`WD ${r['wd_per_yr']:.0f}/thn`) | "
        f"WD `${r['vault']:.0f}` + {cap_tag} → **${r['wealth']:.2f} (`{r['growth']:+.1f}%`)** | "
        f"`{r['tot']}` (`{trd_day:.2f}/hr`) | "
        f"**{r['wr']:.1f}%** / PF {r['pf']:.2f} / `-{r['max_dd']:.1f}%` | "
        f"`{r['worst_day_pct']:+.1f}%` | `{r_pos}/12` / `-{r_wdd:.1f}%` | "
        f"`{mc['bt_prob']:.1f}%` / **`{mc['sh_dd50']:.1f}%`** | {verdict} |"
    )
    return row, r, is_go


def build_report(cands_by_sym, bars_1m_by_sym, specs, start_ms, end_ms):
    mid_ms = start_ms + (end_ms - start_ms) // 2
    hdr = (
        "| Varian Uji 1-Menit (`M5-G8`, P6, $60, 4S, Alt $25) | Thn 1 / Thn 2 | Avg Profit/Bln (`WD/Thn`) | "
        "WD + Modal Kerja → Total Wealth | Trd (`Trd/Hr`) | WR / PF / MaxDD | Worst Day | "
        "Roll 12x90H (`Pos / WorstDD`) | MC 2000x (`Prob / DD>=50%`) | Verdict |"
    )
    sep = "| :--- | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :---: |"

    # Cache sinyal 1m per profil (sess_end_utc, max_hold_min, soft_be_min)
    sig_cache = {}
    for _, sess_end, hold_m, be_m, _ in BOOST_CONFIGS:
        key = (sess_end, hold_m, be_m)
        if key not in sig_cache:
            sig_cache[key] = build_signals_for_profile(cands_by_sym, bars_1m_by_sym, sess_end, hold_m, be_m)

    lines = [
        f"## 🚀 UJI 3 TUAS PENINGKATAN 1-MENIT {SCAN_DAYS} HARI — `M5-G8` (P6, $60, 4 SLOT, ALT $25)",
        f"- **Rentang Data:** `{fmt_date(start_ms)}` s/d `{fmt_date(end_ms)}` | **Syarat Aman:** `PF >= 1.15`, `MaxDD <= 40%`, `MC DD>=50% < 5.0%`",
        "",
        "### 💎 BAGIAN 1: S1 Realistis (Fund `0.01%/8j`, Slip `0.02%`) — 12 Varian Kombinasi",
        hdr, sep,
    ]

    s1_results = []
    exit_dist_targets = {}
    for idx, (lbl, sess_end, hold_m, be_m, cap_mode) in enumerate(BOOST_CONFIGS):
        sigs = sig_cache[(sess_end, hold_m, be_m)]
        row, res, is_go = eval_boost_row(lbl, sigs, specs, start_ms, mid_ms, end_ms, cap_mode, 0.0001, 0.0002)
        lines.append(row)
        s1_results.append((idx, lbl, sess_end, hold_m, be_m, cap_mode, res, is_go))
        if idx in (0, 2, 3, 4, 8):
            exit_dist_targets[lbl] = res

    # Pilih B0 + Top-5 varian terbaik (prioritas GO lalu Wealth tertinggi) untuk S2 Stress-Test
    ranked = sorted(s1_results[1:], key=lambda x: (1 if x[7] else 0, x[6]["wealth"]), reverse=True)
    s2_picks = [s1_results[0]] + ranked[:5]

    lines.extend([
        "",
        "### 🔥 BAGIAN 2: Stress-Test S2 3x (Fund `0.03%/8j`, Slip `0.05%`) — Baseline `B0` vs Top-5",
        hdr, sep,
    ])
    for _, lbl, sess_end, hold_m, be_m, cap_mode, _, _ in s2_picks:
        sigs = sig_cache[(sess_end, hold_m, be_m)]
        row_s2, _, _ = eval_boost_row(f"[S2 3x] {lbl}", sigs, specs, start_ms, mid_ms, end_ms, cap_mode, 0.0003, 0.0005)
        lines.append(row_s2)

    lines.extend([
        "",
        "### 📊 BAGIAN 3: Distribusi Hasil Exit 1-Menit (Efek `12J` & `Soft BE-6J`)",
        "| Varian | Total Trd | TP L1 | TP L2 | TP L3 | Soft BE-6J | Hard SL | Time-Exit |",
        "| :--- | :---: | :---: | :---: | :---: | :---: | :---: | :---: |",
    ])
    for lbl, res in exit_dist_targets.items():
        ec = res["exit_counts"]
        tot = max(1, res["tot"])
        lines.append(
            f"| **{lbl}** | `{res['tot']}` | "
            f"`{ec['TP_L1']}` ({ec['TP_L1']/tot*100:.1f}%) | "
            f"`{ec['TP_L2']}` ({ec['TP_L2']/tot*100:.1f}%) | "
            f"`{ec['TP_L3']}` ({ec['TP_L3']/tot*100:.1f}%) | "
            f"`{ec['SOFT_BE']}` ({ec['SOFT_BE']/tot*100:.1f}%) | "
            f"`{ec['SL']}` ({ec['SL']/tot*100:.1f}%) | "
            f"`{ec['TIME_EXIT']}` ({ec['TIME_EXIT']/tot*100:.1f}%) |"
        )

    return "\n".join(lines)


def main():
    end_ms = int(time.time() * 1000)
    start_ms = end_ms - SCAN_DAYS * 86_400_000
    warmup_start_ms = start_ms - 14 * 86_400_000

    print(f"🚀 UJI 3 TUAS PENINGKATAN 1-MENIT {SCAN_DAYS} HARI — M5-G8 P6 ($60, 4S, Alt $25)...")
    specs = fetch_specs(P6_SYMBOLS)
    features_by_sym = {}
    for idx, sym in enumerate(P6_SYMBOLS, 1):
        print(f"  ⬇️ Fetch 15m Kline {SCAN_DAYS}H [{idx}/{len(P6_SYMBOLS)}]: {sym}...")
        kl = fetch_15m_klines(sym, warmup_start_ms, end_ms)
        if len(kl["t"]) >= 1000:
            features_by_sym[sym] = prepare_symbol_features(kl)

    cands_by_sym, bars_1m_by_sym = fetch_superset_1m_and_cands(features_by_sym, start_ms, end_ms)
    report = build_report(cands_by_sym, bars_1m_by_sym, specs, start_ms, end_ms)
    print("\n" + report)
    summary_path = os.getenv("GITHUB_STEP_SUMMARY", "").strip()
    if summary_path:
        with open(summary_path, "a", encoding="utf-8") as f:
            f.write(report + "\n")


if __name__ == "__main__":
    main()
