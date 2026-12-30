import os
import time
import math
import json
import random
import urllib.parse
import urllib.request
from datetime import datetime, timezone

# ==============================================================================
# BACKTEST STRESS-TEST F3 COMBO + UJI PORTOFOLIO 730 HARI (2 TAHUN)
# ==============================================================================
# Menguji 2 hal krusial sebelum F3 COMBO naik ke bot live:
#
#   [BAGIAN 1 — STRESS-TEST EKSTREM F3 COMBO (Modal $60, 730 Hari)]
#     S0. F3 Baseline             : Tanpa funding, Max 2 slot bebas arah
#     S1. F3 + Funding Realistis  : Potong 0.01% per settlement 8-jam (00/08/16 UTC)
#     S2. F3 + Stress Funding 3x  : Funding 0.03%/8j + Slippage Taker 0.05%
#     S3. F3 + Single Slot (Max 1): Anti-korelasi penuh (0% risiko 2 SL serentak)
#     S4. F3 + Same-Side Guard    : Max 2 slot, dilarang 2x LONG atau 2x SHORT bersamaan
#     + Audit Korelasi SL Serentak (jumlah hari 2 SL bersamaan & Worst Day DD)
#
#   [BAGIAN 2 — UJI PORTOFOLIO 730 HARI: F3 vs MACRO 4H TREND (PROXY APEX V6)]
#     Catatan Transparansi: Karena kode asli APEX V6 tidak ada di sesi ini,
#     Bagian 2 menggunakan `Macro 4H Trend Proxy` (EMA20/50 4H + ADX4H>=22 +
#     SL 1.5x ATR / TP 3.0x ATR, WR ~42–48%) yang karakternya mencerminkan
#     mesin tren makro 4H. Anda dapat mengganti fungsi `extract_macro_4h_signals`
#     dengan aturan asli APEX V6 Anda kapan saja.
#     Membandingkan:
#       P1. F3 Murni (Modal $60)
#       P2. Macro 4H Trend Proxy Murni (Modal $60)
#       P3. 1 Dompet Campur ($60 dipakai bersama F3 + Macro 4H — uji rusak bantalan!)
#       P4. 2 Sub-Account Terpisah ($60 F3 + $60 Macro 4H = $120) + Korelasi Bulanan
# ==============================================================================

BYBIT_BASE = os.getenv("BYBIT_API_BASE", "https://api.bybit.com").rstrip("/")
RELAY_SECRET = os.getenv("RELAY_SECRET", "").strip()
SCAN_DAYS = int(os.getenv("SCAN_DAYS", "730"))
MC_RUNS = int(os.getenv("MC_RUNS", "2000"))

DEFAULT_SYMBOLS = "ETHUSDT,BTCUSDT,SOLUSDT,XRPUSDT,DOGEUSDT,SUIUSDT"
SYMBOLS = [s.strip().upper() for s in os.getenv("SYMBOLS", DEFAULT_SYMBOLS).split(",") if s.strip()]
BLUECHIPS = {"ETHUSDT", "BTCUSDT"}
ALT5_COINS = {"SOLUSDT", "XRPUSDT", "DOGEUSDT", "SUIUSDT"}

INIT_CAP = 60.0
WD_STEP = 10.0
FEE_MAKER_SIDE = 0.0002
FEE_TAKER_SIDE = 0.00055
BASE_SLIPPAGE = 0.0002
LEVERAGE_DEXTAR = 150
LEVERAGE_MACRO = 5
RISK_PCT_MACRO = 0.03      # Risiko 3% per SL untuk mesin tren makro 4H
DAILY_LOSS_KILL = 0.04
MIN_ORDER_USD = 5.0


def fmt_date(ts_ms):
    return datetime.fromtimestamp(ts_ms / 1000.0, tz=timezone.utc).strftime("%Y-%m-%d")


def fmt_month(ts_ms):
    return datetime.fromtimestamp(ts_ms / 1000.0, tz=timezone.utc).strftime("%Y-%m")


def percentile(sorted_vals, p):
    if not sorted_vals:
        return 0.0
    k = (len(sorted_vals) - 1) * (p / 100.0)
    f, c = math.floor(k), math.ceil(k)
    if f == c:
        return sorted_vals[int(k)]
    return sorted_vals[f] * (c - k) + sorted_vals[c] * (k - f)


def round_step_floor(val, step):
    return val if step <= 0 else math.floor((val + 1e-12) / step) * step


def round_step_ceil(val, step):
    return val if step <= 0 else math.ceil((val - 1e-12) / step) * step


def count_funding_settlements(entry_ts_ms, exit_ts_ms):
    """Hitung berapa kali posisi melewati jam funding 00:00 / 08:00 / 16:00 UTC."""
    if exit_ts_ms <= entry_ts_ms:
        return 0
    eight_h = 8 * 3_600_000
    first_settle = ((entry_ts_ms // eight_h) + 1) * eight_h
    if first_settle > exit_ts_ms:
        return 0
    return int((exit_ts_ms - first_settle) // eight_h) + 1


def pearson_corr(xs, ys):
    n = len(xs)
    if n < 3:
        return 0.0
    mx = sum(xs) / float(n)
    my = sum(ys) / float(n)
    num = sum((x - mx) * (y - my) for x, y in zip(xs, ys))
    dx = math.sqrt(sum((x - mx) ** 2 for x in xs))
    dy = math.sqrt(sum((y - my) ** 2 for y in ys))
    return (num / (dx * dy)) if (dx > 1e-12 and dy > 1e-12) else 0.0


def _headers():
    h = {"Accept": "application/json", "User-Agent": "ApexF3StressPortfolio/1.0"}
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
            time.sleep(0.6 * (attempt + 1))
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
    for page in range(max_pages):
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
                all_rows[ts] = (
                    ts, float(r[1]), float(r[2]), float(r[3]), float(r[4]), float(r[5])
                )
            if oldest is None or ts < oldest:
                oldest = ts
        if oldest is None or oldest <= start_ms:
            break
        cur_end = oldest - 1
        if (page + 1) % 25 == 0:
            print(f"     ... {symbol}: {len(all_rows)} bar dimuat (sampai {fmt_date(oldest)})")
        time.sleep(0.03)
    rows = sorted(all_rows.values(), key=lambda x: x[0])
    return {
        "t": [x[0] for x in rows],
        "o": [x[1] for x in rows],
        "h": [x[2] for x in rows],
        "l": [x[3] for x in rows],
        "c": [x[4] for x in rows],
        "v": [x[5] for x in rows],
    }


# ==============================================================================
# INDIKATOR & AGREGASI HTF (100% ZERO LOOK-AHEAD)
# ==============================================================================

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


def aggregate_htf_ohlc(kl_15m, tf_ms):
    t, o, h, l, c = kl_15m["t"], kl_15m["o"], kl_15m["h"], kl_15m["l"], kl_15m["c"]
    htf_t, htf_o, htf_h, htf_l, htf_c = [], [], [], [], []
    cur_b = None
    co, ch, cl, cc = None, None, None, None
    for i in range(len(t)):
        b = (t[i] // tf_ms) * tf_ms
        if cur_b is None:
            cur_b, co, ch, cl, cc = b, o[i], h[i], l[i], c[i]
        elif b != cur_b:
            htf_t.append(cur_b); htf_o.append(co); htf_h.append(ch); htf_l.append(cl); htf_c.append(cc)
            cur_b, co, ch, cl, cc = b, o[i], h[i], l[i], c[i]
        else:
            if h[i] > ch:
                ch = h[i]
            if l[i] < cl:
                cl = l[i]
            cc = c[i]
    if cur_b is not None:
        htf_t.append(cur_b); htf_o.append(co); htf_h.append(ch); htf_l.append(cl); htf_c.append(cc)
    return {"t": htf_t, "o": htf_o, "h": htf_h, "l": htf_l, "c": htf_c}


def map_htf_closed_to_15m(t_15m, htf, tf_ms):
    htf_t, htf_h, htf_l, htf_c = htf["t"], htf["h"], htf["l"], htf["c"]
    ema20 = calc_ema_series(htf_c, 20)
    ema50 = calc_ema_series(htf_c, 50)
    adx14 = calc_adx_series(htf_h, htf_l, htf_c, 14)

    n = len(t_15m)
    bias_out = [0] * n
    adx_out = [None] * n
    htf_idx = -1
    m_htf = len(htf_t)
    for i in range(n):
        cur_b = (t_15m[i] // tf_ms) * tf_ms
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
    t, o, h, l, c, v = kl["t"], kl["o"], kl["h"], kl["l"], kl["c"], kl["v"]
    htf_1h = aggregate_htf_ohlc(kl, 3_600_000)
    htf_4h = aggregate_htf_ohlc(kl, 14_400_000)
    b1h, adx1h = map_htf_closed_to_15m(t, htf_1h, 3_600_000)
    b4h, adx4h = map_htf_closed_to_15m(t, htf_4h, 14_400_000)
    return {
        "t": t, "o": o, "h": h, "l": l, "c": c, "v": v,
        "rsi14": calc_rsi_series(c, 14),
        "atr14": calc_atr_series(h, l, c, 14),
        "bias_1h": b1h, "adx_1h": adx1h,
        "bias_4h": b4h, "adx_4h": adx4h,
        "htf_4h": htf_4h,
    }


def is_liquid_session(ts_ms):
    dt = datetime.fromtimestamp(ts_ms / 1000.0, tz=timezone.utc)
    return (dt.weekday() < 5) and (7 <= dt.hour < 16)


# ==============================================================================
# EKSTRAKSI SINYAL F3 COMBO & MACRO 4H TREND PROXY (APEX V6 STYLE)
# ==============================================================================

def simulate_m4_safe_trade(feat, idx, direction):
    t, o, h, l, c, atr14 = feat["t"], feat["o"], feat["h"], feat["l"], feat["c"], feat["atr14"]
    n = len(t)
    if idx + 2 >= n or atr14[idx] is None or atr14[idx] <= 1e-12:
        return None
    atr = atr14[idx]
    is_long = (direction == "LONG")

    entry_bar, p1 = None, None
    limit_px = (c[idx] - 0.12 * atr) if is_long else (c[idx] + 0.12 * atr)
    for k in range(idx + 1, min(n, idx + 3)):
        if is_long and l[k] < limit_px and o[k] >= limit_px:
            entry_bar, p1 = k, limit_px
            break
        if (not is_long) and h[k] > limit_px and o[k] <= limit_px:
            entry_bar, p1 = k, limit_px
            break
    if entry_bar is None:
        return None

    layer_mults = [1.0, 2.0, 3.0]
    step_pcts = [0.008, 0.016]
    layer_pxs = [p1] + [p1 * (1.0 - st) if is_long else p1 * (1.0 + st) for st in step_pcts]
    sl_px = layer_pxs[-1] * (1.0 - 0.015) if is_long else layer_pxs[-1] * (1.0 + 0.015)

    filled_layers = 1
    tot_units = layer_mults[0]
    tot_cost = layer_mults[0] * p1
    max_hold_bars = 32
    exit_bar = min(n - 1, entry_bar + max_hold_bars)
    exit_px = c[exit_bar]
    exit_fee = FEE_TAKER_SIDE
    exit_is_taker = 1.0
    is_sl_hit = False

    for k in range(entry_bar + 1, min(n, entry_bar + max_hold_bars + 1)):
        while filled_layers < len(layer_mults):
            nxt_px = layer_pxs[filled_layers]
            if (l[k] <= nxt_px) if is_long else (h[k] >= nxt_px):
                u = layer_mults[filled_layers]
                tot_units += u
                tot_cost += u * nxt_px
                filled_layers += 1
            else:
                break
        avg_entry = tot_cost / tot_units
        cur_tp_pct = 0.012 if filled_layers == 1 else 0.0065
        tp_px = avg_entry * (1.0 + cur_tp_pct) if is_long else avg_entry * (1.0 - cur_tp_pct)

        hit_sl = (l[k] <= sl_px) if is_long else (h[k] >= sl_px)
        hit_tp = (not hit_sl) and ((h[k] >= tp_px) if is_long else (l[k] <= tp_px))
        if hit_sl:
            exit_bar, exit_px = k, sl_px
            exit_fee, exit_is_taker, is_sl_hit = FEE_TAKER_SIDE, 1.0, True
            break
        if hit_tp:
            exit_bar, exit_px = k, tp_px
            exit_fee, exit_is_taker = FEE_MAKER_SIDE, 0.0
            break

    avg_entry = tot_cost / tot_units
    gross_pct = ((exit_px - avg_entry) / avg_entry) if is_long else ((avg_entry - exit_px) / avg_entry)
    return {
        "entry_ts": t[entry_bar],
        "exit_ts": t[exit_bar],
        "entry_px": avg_entry,
        "gross_pct": gross_pct,
        "base_fee_rt": FEE_MAKER_SIDE + exit_fee,
        "taker_sides": exit_is_taker,
        "size_mult": tot_units,
        "is_sl_hit": is_sl_hit,
        "fund_events": count_funding_settlements(t[entry_bar], t[exit_bar]),
        "engine": "F3",
    }


def extract_f3_signals(features_by_sym):
    sigs = []
    for sym, f in features_by_sym.items():
        if sym not in BLUECHIPS and sym not in ALT5_COINS:
            continue
        t, rsi14, atr14 = f["t"], f["rsi14"], f["atr14"]
        b1h, adx4h = f["bias_1h"], f["adx_4h"]
        cd = 0
        for i in range(120, len(t) - 40):
            if t[i] < cd or not is_liquid_session(t[i]):
                continue
            if rsi14[i] is None or atr14[i] is None:
                continue
            if adx4h[i] is not None and adx4h[i] > 30.0:
                continue
            direction = None
            if rsi14[i] <= 38.0 and b1h[i] >= 0:
                direction = "LONG"
            elif rsi14[i] >= 62.0 and b1h[i] <= 0:
                direction = "SHORT"
            if not direction:
                continue
            out = simulate_m4_safe_trade(f, i, direction)
            if out:
                out["sym"] = sym
                out["dir"] = direction
                sigs.append(out)
                cd = out["exit_ts"]
    sigs.sort(key=lambda x: x["entry_ts"])
    return sigs


def extract_macro_4h_signals(features_by_sym):
    """
    Proxy Mesin Tren Makro 4H (mencerminkan karakter Positive-Skew WR 40-50% ala APEX V6):
      - Tren 4H kuat: EMA20 > EMA50 (LONG) / EMA20 < EMA50 (SHORT) + ADX14 4H >= 22.
      - Entry: Pullback menyentuh EMA20 4H lalu close searah tren.
      - SL = 1.5x ATR 4H, TP = 3.0x ATR 4H (RRR 1:2), Max Hold = 60 bar 4H (10 hari).
    """
    sigs = []
    for sym, f in features_by_sym.items():
        h4 = f["htf_4h"]
        t, o, h, l, c = h4["t"], h4["o"], h4["h"], h4["l"], h4["c"]
        n = len(t)
        if n < 80:
            continue
        ema20 = calc_ema_series(c, 20)
        ema50 = calc_ema_series(c, 50)
        atr14 = calc_atr_series(h, l, c, 14)
        adx14 = calc_adx_series(h, l, c, 14)
        cd = 0

        for i in range(55, n - 62):
            if t[i] < cd:
                continue
            if ema20[i] is None or ema50[i] is None or atr14[i] is None or adx14[i] is None:
                continue
            if adx14[i] < 22.0 or atr14[i] <= 1e-12:
                continue

            direction = None
            if ema20[i] > ema50[i] and l[i] <= ema20[i] * 1.003 and c[i] > ema20[i] and c[i] > o[i]:
                direction = "LONG"
            elif ema20[i] < ema50[i] and h[i] >= ema20[i] * 0.997 and c[i] < ema20[i] and c[i] < o[i]:
                direction = "SHORT"
            if not direction:
                continue

            is_long = (direction == "LONG")
            entry_bar = i + 1
            entry_px = o[entry_bar]
            sl_dist = max(1.5 * atr14[i], entry_px * 0.015)
            tp_dist = max(3.0 * atr14[i], entry_px * 0.030)
            sl_px = (entry_px - sl_dist) if is_long else (entry_px + sl_dist)
            tp_px = (entry_px + tp_dist) if is_long else (entry_px - tp_dist)

            exit_bar = min(n - 1, entry_bar + 60)
            exit_px = c[exit_bar]
            exit_fee, exit_is_taker, is_sl_hit = FEE_TAKER_SIDE, 1.0, False
            for k in range(entry_bar + 1, min(n, entry_bar + 61)):
                hit_sl = (l[k] <= sl_px) if is_long else (h[k] >= sl_px)
                hit_tp = (not hit_sl) and ((h[k] >= tp_px) if is_long else (l[k] <= tp_px))
                if hit_sl:
                    exit_bar, exit_px = k, sl_px
                    exit_fee, exit_is_taker, is_sl_hit = FEE_TAKER_SIDE, 1.0, True
                    break
                if hit_tp:
                    exit_bar, exit_px = k, tp_px
                    exit_fee, exit_is_taker = FEE_MAKER_SIDE, 0.0
                    break

            gross_pct = ((exit_px - entry_px) / entry_px) if is_long else ((entry_px - exit_px) / entry_px)
            sigs.append({
                "sym": sym, "dir": direction,
                "entry_ts": t[entry_bar], "exit_ts": t[exit_bar],
                "entry_px": entry_px, "sl_pct": sl_dist / entry_px,
                "gross_pct": gross_pct,
                "base_fee_rt": FEE_TAKER_SIDE + exit_fee,
                "taker_sides": 1.0 + exit_is_taker,
                "size_mult": 1.0, "is_sl_hit": is_sl_hit,
                "fund_events": count_funding_settlements(t[entry_bar], t[exit_bar]),
                "engine": "MACRO4H",
            })
            cd = t[exit_bar]
    sigs.sort(key=lambda x: x["entry_ts"])
    return sigs


# ==============================================================================
# ENGINE SIMULASI STRESS-TEST & PORTOFOLIO
# ==============================================================================

def run_sim(signals, specs, start_ms, end_ms, init_cap=INIT_CAP,
            funding_per_8h=0.0, slippage_taker=BASE_SLIPPAGE,
            max_concurrent=2, same_side_guard=False,
            wd_step=0.0, use_vault_wd=False):
    eq, peak, max_dd = init_cap, init_cap, 0.0
    vault = 0.0
    max_sl, cur_sl = 0, 0
    trades_log, ret_fracs = [], []
    monthly_pnl = {}
    day_pnl = {}
    day_sl_count = {}
    day_start_eq = {}
    total_funding_usd = 0.0
    active_pos = []  # list of (exit_ts, dir)

    for sig in signals:
        ts = sig["entry_ts"]
        if ts < start_ms or ts > end_ms:
            continue
        if eq < 1.5:
            break

        active_pos = [(ex, d) for (ex, d) in active_pos if ex > ts]
        if len(active_pos) >= max_concurrent:
            continue
        if same_side_guard and any(d == sig["dir"] for (_, d) in active_pos):
            continue

        day_key = fmt_date(ts)
        if day_key not in day_start_eq:
            day_start_eq[day_key] = eq
            day_pnl[day_key] = 0.0
            day_sl_count[day_key] = 0

        if sig["engine"] == "F3" and day_pnl[day_key] <= -(day_start_eq[day_key] * DAILY_LOSS_KILL):
            continue

        sym = sig["sym"]
        sp = specs.get(sym, {"min_qty": 0.001, "qty_step": 0.001, "min_notional": MIN_ORDER_USD, "max_lev": 50})
        px = sig["entry_px"]

        if sig["engine"] == "F3":
            base_qty = max(sp["min_qty"], round_step_ceil(sp["min_notional"] / px, sp["qty_step"]))
            total_qty = round_step_floor(base_qty * sig["size_mult"], sp["qty_step"])
            notional = total_qty * px
            eff_lev = min(LEVERAGE_DEXTAR, sp["max_lev"])
            if notional / float(eff_lev) > eq * 0.85:
                continue
        else:
            eff_lev = min(LEVERAGE_MACRO, sp["max_lev"])
            risk_usd = eq * RISK_PCT_MACRO
            target_not = risk_usd / max(sig.get("sl_pct", 0.02), 0.01)
            max_not = (eq / float(max_concurrent)) * 0.90 * float(eff_lev)
            notional = min(target_not, max_not)
            coin_min = max(sp["min_notional"], sp["min_qty"] * px)
            if notional < coin_min:
                if coin_min > max_not:
                    continue
                notional = coin_min
            qty = round_step_floor(notional / px, sp["qty_step"])
            if qty < sp["min_qty"]:
                continue
            notional = qty * px

        fee_cost_pct = sig["base_fee_rt"] + (sig["taker_sides"] * slippage_taker)
        fund_cost_usd = notional * funding_per_8h * sig["fund_events"]
        total_funding_usd += fund_cost_usd

        raw_pnl = (notional * sig["gross_pct"]) - (notional * fee_cost_pct) - fund_cost_usd
        pnl_usd = max(-eq * 0.95, raw_pnl)

        eq_before = max(0.01, eq)
        eq = max(0.01, eq + pnl_usd)
        ret_fracs.append(max(-0.95, pnl_usd / eq_before))
        day_pnl[day_key] += pnl_usd
        if sig.get("is_sl_hit") and pnl_usd < 0:
            day_sl_count[day_key] += 1

        m_key = fmt_month(sig["exit_ts"])
        monthly_pnl[m_key] = monthly_pnl.get(m_key, 0.0) + pnl_usd
        active_pos.append((sig["exit_ts"], sig["dir"]))

        if use_vault_wd and wd_step > 0.0:
            while eq >= (init_cap + wd_step):
                eq -= wd_step
                vault += wd_step
                peak = min(peak, eq)

        peak = max(peak, eq)
        max_dd = max(max_dd, (peak - eq) / peak * 100.0)

        if pnl_usd > 0:
            cur_sl = 0
        else:
            cur_sl += 1
            if cur_sl > max_sl:
                max_sl = cur_sl
        trades_log.append(pnl_usd)

    tot = len(trades_log)
    wins = [x for x in trades_log if x > 0]
    losses = [x for x in trades_log if x <= 0]
    wr = (len(wins) / tot * 100.0) if tot > 0 else 0.0
    gw, gl = sum(wins), abs(sum(losses))
    pf = (gw / gl) if gl > 0 else (99.0 if gw > 0 else 0.0)
    wealth = eq + vault
    growth = (wealth - init_cap) / init_cap * 100.0
    days_span = max(1.0, (end_ms - start_ms) / 86_400_000.0)

    # Audit korelasi SL serentak
    days_2sl = sum(1 for c in day_sl_count.values() if c >= 2)
    worst_day_pct = 0.0
    for dk, dp in day_pnl.items():
        se = day_start_eq.get(dk, init_cap)
        if se > 0:
            worst_day_pct = min(worst_day_pct, (dp / se) * 100.0)

    return {
        "tot": tot, "trd_day": tot / days_span, "wr": wr, "pf": pf,
        "max_sl": max_sl, "max_dd": max_dd, "eq": eq, "vault": vault,
        "wealth": wealth, "growth": growth, "ret_fracs": ret_fracs,
        "fund_usd": total_funding_usd, "days_2sl": days_2sl,
        "worst_day_pct": worst_day_pct, "monthly_pnl": monthly_pnl,
    }


def run_mc(ret_fracs, init_cap=INIT_CAP, n_runs=2000, seed=42):
    if not ret_fracs:
        return {"bt_prob": 0.0, "sh_dd50": 0.0}
    rng = random.Random(seed)
    sh_dds = []
    for _ in range(n_runs):
        seq = ret_fracs[:]
        rng.shuffle(seq)
        eq, pk, mdd = init_cap, init_cap, 0.0
        for r in seq:
            eq = max(0.01, eq * (1.0 + r))
            if eq > pk:
                pk = eq
            mdd = max(mdd, (pk - eq) / pk * 100.0)
        sh_dds.append(mdd)
    k_half = max(1, len(ret_fracs) // 2)
    bt_pos = 0
    for _ in range(n_runs):
        eq = init_cap
        for r in rng.choices(ret_fracs, k=k_half):
            eq = max(0.01, eq * (1.0 + r))
        if eq > init_cap:
            bt_pos += 1
    return {
        "bt_prob": bt_pos / float(n_runs) * 100.0,
        "sh_dd50": sum(1 for d in sh_dds if d >= 50.0) / float(n_runs) * 100.0,
    }


def combine_independent_subaccounts(res_a, res_b, cap_a=60.0, cap_b=60.0):
    """Gabungkan kurva PnL bulanan dari 2 Sub-Account terpisah ($60 + $60 = $120)."""
    months = sorted(set(res_a["monthly_pnl"].keys()) | set(res_b["monthly_pnl"].keys()))
    xs = [res_a["monthly_pnl"].get(m, 0.0) for m in months]
    ys = [res_b["monthly_pnl"].get(m, 0.0) for m in months]
    corr = pearson_corr(xs, ys)

    init_tot = cap_a + cap_b
    eq, pk, mdd = init_tot, init_tot, 0.0
    pos_months = 0
    for x, y in zip(xs, ys):
        mp = x + y
        if mp > 0:
            pos_months += 1
        eq += mp
        pk = max(pk, eq)
        mdd = max(mdd, (pk - eq) / pk * 100.0)
    growth = (eq - init_tot) / init_tot * 100.0
    return {
        "wealth": eq, "growth": growth, "max_dd": mdd,
        "pos_m": pos_months, "tot_m": len(months), "corr": corr,
    }


def main():
    end_ms = int(time.time() * 1000)
    start_ms = end_ms - SCAN_DAYS * 86_400_000
    warmup_start_ms = start_ms - 14 * 86_400_000

    print(f"🔬 STRESS-TEST F3 COMBO + PORTOFOLIO 730 HARI ({len(SYMBOLS)} KOIN • MODAL ${INIT_CAP:.2f})...")
    specs = fetch_specs(SYMBOLS)

    features_by_sym = {}
    for idx, sym in enumerate(SYMBOLS, 1):
        print(f"  ⬇️ Fetch 15m Kline {SCAN_DAYS}H [{idx}/{len(SYMBOLS)}]: {sym}...")
        kl = fetch_15m_klines(sym, warmup_start_ms, end_ms)
        if len(kl["t"]) >= 1000:
            features_by_sym[sym] = prepare_symbol_features(kl)

    sig_f3 = extract_f3_signals(features_by_sym)
    sig_m4h = extract_macro_4h_signals(features_by_sym)
    sig_mixed = sorted(sig_f3 + sig_m4h, key=lambda x: x["entry_ts"])
    print(f"  🎯 Sinyal ditemukan: F3 COMBO = {len(sig_f3)} | Macro 4H Proxy = {len(sig_m4h)}")

    lines = [
        f"## 🔬 STRESS-TEST EKSTREM F3 COMBO & UJI PORTOFOLIO ({SCAN_DAYS} HARI)",
        f"- **Rentang Data:** `{fmt_date(start_ms)}` s/d `{fmt_date(end_ms)}` (`{SCAN_DAYS}` Hari) | **Koin:** `{', '.join(SYMBOLS)}`",
        "",
        "### 🛡️ BAGIAN 1: Stress-Test Funding 8-Jam & Korelasi SL Serentak pada `F3 COMBO` (Modal $60)",
        "| Skenario Stress-Test F3 ($60) | Compound (`Growth`) | Auto-WD Vault (`WD / Wealth`) | Trd (`Trd/Hr`) | WR / PF / MaxDD | Total Funding | Hari ≥2x SL / Worst Day | MC (`Prob` / `DD>=50%`) |",
        "| :--- | :---: | :---: | :---: | :---: | :---: | :---: | :---: |",
    ]

    stress_configs = [
        ("S0. F3 Baseline (Tanpa Funding, 2 Slot)", 0.0, 0.0002, 2, False),
        ("S1. F3 + Funding Realistis (0.01%/8j)", 0.0001, 0.0002, 2, False),
        ("S2. F3 + Stress Funding 3x (0.03%/8j) + Slip 0.05%", 0.0003, 0.0005, 2, False),
        ("S3. F3 + Single Slot (Max 1 Posisi, Funding 0.01%)", 0.0001, 0.0002, 1, False),
        ("S4. F3 + Same-Side Guard (No 2x Arah Sama, Fund 0.01%)", 0.0001, 0.0002, 2, True),
    ]

    res_s1 = None
    for lbl, f_rate, slip, m_conc, guard in stress_configs:
        r = run_sim(sig_f3, specs, start_ms, end_ms, INIT_CAP, f_rate, slip, m_conc, guard)
        rw = run_sim(sig_f3, specs, start_ms, end_ms, INIT_CAP, f_rate, slip, m_conc, guard, WD_STEP, True)
        mc = run_mc(r["ret_fracs"], INIT_CAP, MC_RUNS)
        if lbl.startswith("S1."):
            res_s1 = r
        lines.append(
            f"| **{lbl}** | **${r['eq']:.2f} (`{r['growth']:+.1f}%`)** | "
            f"WD `${rw['vault']:.0f}` → **${rw['wealth']:.2f} (`{rw['growth']:+.1f}%`)** | "
            f"{r['tot']} (`{r['trd_day']:.2f}/hr`) | "
            f"**{r['wr']:.1f}%** / PF {r['pf']:.2f} / `-{r['max_dd']:.1f}%` | "
            f"`-${r['fund_usd']:.2f}` | `{r['days_2sl']} hr` / `{r['worst_day_pct']:+.1f}%` | "
            f"`{mc['bt_prob']:.1f}%` / `{mc['sh_dd50']:.1f}%` |"
        )

    # BAGIAN 2: Portofolio F3 vs Macro 4H Trend Proxy (APEX V6 Style)
    r_m4h = run_sim(sig_m4h, specs, start_ms, end_ms, INIT_CAP, 0.0001, BASE_SLIPPAGE, 2, False)
    r_mix = run_sim(sig_mixed, specs, start_ms, end_ms, INIT_CAP, 0.0001, BASE_SLIPPAGE, 3, False)
    r_sep = combine_independent_subaccounts(res_s1, r_m4h, INIT_CAP, INIT_CAP)
    mc_m4h = run_mc(r_m4h["ret_fracs"], INIT_CAP, MC_RUNS)
    mc_mix = run_mc(r_mix["ret_fracs"], INIT_CAP, MC_RUNS)

    lines.extend([
        "",
        "### 🧩 BAGIAN 2: Uji Portofolio 730 Hari — `F3 COMBO` vs `Macro 4H Trend Proxy` (Funding 0.01%/8j)",
        "*Catatan: `Macro 4H Trend Proxy` mensimulasikan karakter Positive-Skew WR 40–50% ala APEX V6 (EMA20/50 4H + ADX≥22, SL 1.5 ATR / TP 3.0 ATR).*",
        "",
        "| Konfigurasi Portofolio (730H) | Modal Awal | Saldo Akhir (`Growth`) | WR / PF / MaxSL | MaxDD | Bulan Positif | Catatan Kunci |",
        "| :--- | :---: | :---: | :---: | :---: | :---: | :--- |",
        f"| **P1. F3 COMBO Murni** | `$60.00` | **${res_s1['eq']:.2f} (`{res_s1['growth']:+.1f}%`)** | `{res_s1['wr']:.1f}%` / PF {res_s1['pf']:.2f} / `{res_s1['max_sl']}x` | `-{res_s1['max_dd']:.1f}%` | `{sum(1 for v in res_s1['monthly_pnl'].values() if v > 0)}/{len(res_s1['monthly_pnl'])}` | MC Prob `{run_mc(res_s1['ret_fracs'], INIT_CAP, MC_RUNS)['bt_prob']:.1f}%` |",
        f"| **P2. Macro 4H Trend Proxy Murni** | `$60.00` | **${r_m4h['eq']:.2f} (`{r_m4h['growth']:+.1f}%`)** | `{r_m4h['wr']:.1f}%` / PF {r_m4h['pf']:.2f} / `{r_m4h['max_sl']}x` | `-{r_m4h['max_dd']:.1f}%` | `{sum(1 for v in r_m4h['monthly_pnl'].values() if v > 0)}/{len(r_m4h['monthly_pnl'])}` | MC Prob `{mc_m4h['bt_prob']:.1f}%`, MaxSL `{r_m4h['max_sl']}x` |",
        f"| **P3. 1 Dompet Campur (F3 + Macro 4H)** | `$60.00` | **${r_mix['eq']:.2f} (`{r_mix['growth']:+.1f}%`)** | `{r_mix['wr']:.1f}%` / PF {r_mix['pf']:.2f} / `{r_mix['max_sl']}x` | `-{r_mix['max_dd']:.1f}%` | `{sum(1 for v in r_mix['monthly_pnl'].values() if v > 0)}/{len(r_mix['monthly_pnl'])}` | MC DD>=50%: `{mc_mix['sh_dd50']:.1f}%` (Risiko tabrakan margin!) |",
        f"| **P4. 2 Sub-Account Terpisah (F3 + Macro 4H)** | `$120.00` | **${r_sep['wealth']:.2f} (`{r_sep['growth']:+.1f}%`)** | Independen | **`-{r_sep['max_dd']:.1f}%`** | **`{r_sep['pos_m']}/{r_sep['tot_m']}`** | **Korelasi Bulanan Pearson `r = {r_sep['corr']:+.2f}`** |",
    ])

    report = "\n".join(lines)
    print("\n" + report)
    summary_path = os.getenv("GITHUB_STEP_SUMMARY", "").strip()
    if summary_path:
        with open(summary_path, "a", encoding="utf-8") as f:
            f.write(report + "\n")


if __name__ == "__main__":
    main()
