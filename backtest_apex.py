import os
import time
import math
import json
import bisect
import urllib.parse
import urllib.request

# ==============================================================================
# BACKTEST 9 SKENARIO: APEX (NO-BE + SL>EMA28) vs MINI SWING FUTURES (SR vs ATR)
# ==============================================================================
BYBIT_BASE = os.getenv("BYBIT_API_BASE", "https://api.bybit.com").rstrip("/")
RELAY_SECRET = os.getenv("RELAY_SECRET", "").strip()
DAYS = int(os.getenv("BACKTEST_DAYS", "180"))

TOP7_COINS = ["NEARUSDT", "ETHUSDT", "SUIUSDT", "XRPUSDT", "BNBUSDT", "LINKUSDT", "AVAXUSDT"]
FETCH_COINS = TOP7_COINS + ["BTCUSDT"]

INITIAL_CAPITAL = 14.50
MAX_SLOTS = 2
LEVERAGE = 10
RISK_PCT = 0.04          # 4% risiko per trade (seimbang untuk adu 9 skenario)
FEE_RT_PCT = 0.0010      # 0.10% pulang-pergi (konservatif)
MIN_ORDER_USD = 5.0

# ==============================================================================
# FETCH DATA 15M BYBIT V5 & RESAMPLE KE 30M, 1H, 4H
# ==============================================================================
def _headers():
    h = {"Accept": "application/json", "User-Agent": "ApexVsMiniSwingBT/1.0"}
    if RELAY_SECRET:
        h["x-relay-secret"] = RELAY_SECRET
    return h

def fetch_klines_15m(symbol, start_ms, end_ms):
    all_rows = {}
    cur_end = end_ms
    step_ms = 15 * 60 * 1000
    max_pages = int((end_ms - start_ms) / (1000 * step_ms)) + 5
    for _ in range(max_pages):
        qs = urllib.parse.urlencode({
            "category": "linear", "symbol": symbol,
            "interval": "15", "limit": 1000, "end": cur_end
        })
        url = f"{BYBIT_BASE}/v5/market/kline?{qs}"
        req = urllib.request.Request(url, headers=_headers(), method="GET")
        try:
            with urllib.request.urlopen(req, timeout=15) as resp:
                data = json.loads(resp.read().decode())
                raw = data.get("result", {}).get("list", []) if data.get("retCode") == 0 else []
        except Exception as e:
            print(f"⚠️ Gagal fetch {symbol} 15m: {e}")
            break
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
        time.sleep(0.03)

    rows = [all_rows[k] for k in sorted(all_rows.keys())]
    if len(rows) < 400:
        return None
    return {
        "t": [x[0] for x in rows], "o": [x[1] for x in rows], "h": [x[2] for x in rows],
        "l": [x[3] for x in rows], "c": [x[4] for x in rows], "v": [x[5] for x in rows],
    }

def resample_ohlcv(k15, tf_min):
    if tf_min == 15:
        return k15
    bucket_ms = tf_min * 60 * 1000
    out_t, out_o, out_h, out_l, out_c, out_v = [], [], [], [], [], []
    cur_b = None
    for i in range(len(k15["t"])):
        b = (k15["t"][i] // bucket_ms) * bucket_ms
        if b != cur_b:
            cur_b = b
            out_t.append(b)
            out_o.append(k15["o"][i])
            out_h.append(k15["h"][i])
            out_l.append(k15["l"][i])
            out_c.append(k15["c"][i])
            out_v.append(k15["v"][i])
        else:
            if k15["h"][i] > out_h[-1]: out_h[-1] = k15["h"][i]
            if k15["l"][i] < out_l[-1]: out_l[-1] = k15["l"][i]
            out_c[-1] = k15["c"][i]
            out_v[-1] += k15["v"][i]
    return {"t": out_t, "o": out_o, "h": out_h, "l": out_l, "c": out_c, "v": out_v}

# ==============================================================================
# INDIKATOR KUANTITATIF
# ==============================================================================
def ema_series(vals, period):
    n = len(vals)
    if n < period: return [None] * n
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
    if n < period: return [None] * n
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
    if n <= period: return out
    gains, losses = [0.0], [0.0]
    for i in range(1, n):
        d = c[i] - c[i - 1]
        gains.append(max(d, 0.0))
        losses.append(max(-d, 0.0))
    ag, al = wilder_rma(gains[1:], period), wilder_rma(losses[1:], period)
    for i in range(len(ag)):
        if ag[i] is None or al[i] is None: continue
        out[i + 1] = (100.0 if ag[i] > 0 else 50.0) if al[i] <= 1e-12 else 100.0 - (100.0 / (1.0 + ag[i] / al[i]))
    return out

def adx_di_series(h, l, c, period=14):
    n = len(c)
    adx_o, pdi_o, mdi_o = [0.0] * n, [0.0] * n, [0.0] * n
    if n < period * 2 + 2: return adx_o, pdi_o, mdi_o
    tr_s, pdm_s, mdm_s = [], [], []
    for i in range(1, n):
        up, dn = h[i] - h[i - 1], l[i - 1] - l[i]
        pdm_s.append(up if (up > dn and up > 0) else 0.0)
        mdm_s.append(dn if (dn > up and dn > 0) else 0.0)
        tr_s.append(max(h[i] - l[i], abs(h[i] - c[i - 1]), abs(l[i] - c[i - 1])))
    sm_tr, sm_p, sm_m = wilder_rma(tr_s, period), wilder_rma(pdm_s, period), wilder_rma(mdm_s, period)
    dx_vals, dx_idx = [], []
    for i, (tv, pv, mv) in enumerate(zip(sm_tr, sm_p, sm_m)):
        if tv is None or tv <= 1e-12: continue
        pdi, mdi = 100.0 * pv / tv, 100.0 * mv / tv
        pdi_o[i + 1], mdi_o[i + 1] = pdi, mdi
        den = pdi + mdi
        dx_vals.append(100.0 * abs(pdi - mdi) / den if den > 1e-12 else 0.0)
        dx_idx.append(i + 1)
    adx_s = wilder_rma(dx_vals, period)
    for idx, val in zip(dx_idx, adx_s):
        if val is not None: adx_o[idx] = val
    return adx_o, pdi_o, mdi_o

def chop_series(h, l, c, period=14):
    n = len(c)
    out = [50.0] * n
    log_p = math.log10(period)
    for i in range(period, n):
        tr_sum = sum(max(h[k] - l[k], abs(h[k] - c[k - 1]), abs(l[k] - c[k - 1])) for k in range(i - period + 1, i + 1))
        rng = max(h[i - period + 1:i + 1]) - min(l[i - period + 1:i + 1])
        out[i] = 100.0 if (rng <= 1e-12 or tr_sum <= 0) else (100.0 * math.log10(tr_sum / rng) / log_p)
    return out

def er_series(c, period=10):
    n = len(c)
    out = [0.0] * n
    for i in range(period, n):
        direction = abs(c[i] - c[i - period])
        vol = sum(abs(c[k] - c[k - 1]) for k in range(i - period + 1, i + 1))
        out[i] = (direction / vol) if vol > 1e-12 else 0.0
    return out

def precompute_tf(kl):
    h, l, c, v, t = kl["h"], kl["l"], kl["c"], kl["v"], kl["t"]
    adx, pdi, mdi = adx_di_series(h, l, c, 14)
    return {
        "kl": kl, "t_idx": {ts: i for i, ts in enumerate(t)},
        "ema7": ema_series(c, 7), "ema9": ema_series(c, 9), "ema14": ema_series(c, 14),
        "ema20": ema_series(c, 20), "ema28": ema_series(c, 28), "ema50": ema_series(c, 50),
        "atr": atr_series(h, l, c, 14), "rsi": rsi_series(c, 14),
        "adx": adx, "pdi": pdi, "mdi": mdi,
        "chop": chop_series(h, l, c, 14), "er": er_series(c, 10),
    }

def nearest_sr_4h(h4, l4, c4, i4, entry_px, direction):
    """Deteksi S/R struktural 4H (Pivot 4H + Donchian 20 + BB 20) dari Mini Swing.py."""
    win_h = h4[max(0, i4 - 60):i4 + 1]
    win_l = l4[max(0, i4 - 60):i4 + 1]
    win_c = c4[max(0, i4 - 19):i4 + 1]
    mid = sum(win_c) / float(len(win_c))
    std = math.sqrt(sum((x - mid) ** 2 for x in win_c) / float(len(win_c)))

    if direction == "LONG":
        cands = [max(h4[max(0, i4 - 20):i4 + 1]), mid + 2.0 * std]
        for k in range(2, len(win_h) - 2):
            if win_h[k] >= max(win_h[k - 2:k + 3]):
                cands.append(win_h[k])
        valid = [p for p in cands if p > entry_px * 1.004]
        return min(valid) if valid else 0.0
    else:
        cands = [min(l4[max(0, i4 - 20):i4 + 1]), mid - 2.0 * std]
        for k in range(2, len(win_l) - 2):
            if win_l[k] <= min(win_l[k - 2:k + 3]):
                cands.append(win_l[k])
        valid = [p for p in cands if p < entry_px * 0.996]
        return max(valid) if valid else 0.0

# ==============================================================================
# ENGINE SIMULATOR PORTOFOLIO (MAX SLOT 2 | MODAL $14.50 | 10x)
# ==============================================================================
def run_strategy_sim(data_by_tf, tf_min, start_ms, strategy="APEX"):
    """
    strategy:
      - "APEX"       : Apex Quant V3 (No BE+, SL wajib di luar EMA28)
      - "MSW_SR"     : Mini Swing Futures (Long/Short + Structural S/R Headroom)
      - "MSW_ATR"    : Mini Swing Futures (Long/Short + Pure ATR S/R)
    """
    all_ts = sorted({ts for s in TOP7_COINS if s in data_by_tf[tf_min] for ts in data_by_tf[tf_min][s]["kl"]["t"] if ts >= start_ms})
    btc_4h = data_by_tf[240].get("BTCUSDT")
    btc_1h = data_by_tf[60].get("BTCUSDT")

    eq, peak, max_dd = INITIAL_CAPITAL, INITIAL_CAPITAL, 0.0
    max_sl, cur_sl = 0, 0
    open_pos, trades_log = {}, []

    for ts in all_ts:
        # 1. KAWAL POSISI AKTIF (NO BE+ LOCK -> MURNI SL ATAU TP)
        for sym in list(open_pos.keys()):
            pc = data_by_tf[tf_min][sym]
            i = pc["t_idx"].get(ts)
            if i is None: continue
            pos = open_pos[sym]
            h, l = pc["kl"]["h"][i], pc["kl"]["l"][i]
            is_long = pos["d"] == "LONG"
            hit_sl = (l <= pos["sl"]) if is_long else (h >= pos["sl"])
            hit_tp = (h >= pos["tp"]) if is_long else (l <= pos["tp"])

            if hit_sl or hit_tp:
                exit_px = pos["sl"] if hit_sl else pos["tp"]
                pnl_pct = ((exit_px - pos["entry"]) / pos["entry"]) if is_long else ((pos["entry"] - exit_px) / pos["entry"])
                pnl_usd = pos["notional"] * (pnl_pct - FEE_RT_PCT)
                used_margin = pos["notional"] / float(LEVERAGE)
                pnl_usd = max(-used_margin, pnl_usd)

                eq = max(0.01, eq + pnl_usd)
                if eq > peak: peak = eq
                dd = (peak - eq) / peak * 100.0
                if dd > max_dd: max_dd = dd

                status = "TP" if pnl_usd > 0 else "SL"
                if status == "SL":
                    cur_sl += 1
                    if cur_sl > max_sl: max_sl = cur_sl
                else:
                    cur_sl = 0

                trades_log.append({"status": status, "pnl_usd": pnl_usd})
                del open_pos[sym]

        if len(open_pos) >= MAX_SLOTS:
            continue

        # 2. SCAN SINYAL BARU
        candidates = []
        for sym in TOP7_COINS:
            if sym in open_pos or sym not in data_by_tf[tf_min]:
                continue
            pc_t = data_by_tf[tf_min][sym]
            pc_1h = data_by_tf[60][sym]
            pc_4h = data_by_tf[240][sym]

            i = pc_t["t_idx"].get(ts)
            if i is None or i < 55: continue
            i1 = bisect.bisect_right(pc_1h["kl"]["t"], ts) - 1
            i4 = bisect.bisect_right(pc_4h["kl"]["t"], ts) - 1
            if i1 < 55 or i4 < 55: continue

            c_px = pc_t["kl"]["c"][i]
            o_px = pc_t["kl"]["o"][i]
            h_px = pc_t["kl"]["h"][i]
            l_px = pc_t["kl"]["l"][i]

            if strategy == "APEX":
                # --- APEX QUANT V3 (NO BE + SL WAJIB DI LUAR EMA28) ---
                ema20_4h = pc_4h["ema20"][i4]
                ema50_1h = pc_1h["ema50"][i1]
                if ema20_4h is None or ema50_1h is None: continue
                adx1, pdi1, mdi1 = pc_1h["adx"][i1], pc_1h["pdi"][i1], pc_1h["mdi"][i1]
                chop1, er1 = pc_1h["chop"][i1], pc_1h["er"][i1]
                if adx1 < 18.0 or chop1 > 55.0 or er1 < 0.25: continue

                d = None
                if c_px > ema20_4h and c_px > ema50_1h and pdi1 > mdi1: d = "LONG"
                elif c_px < ema20_4h and c_px < ema50_1h and mdi1 > pdi1: d = "SHORT"
                if not d: continue

                e7, e14, e20, e28, atr_t = pc_t["ema7"][i], pc_t["ema14"][i], pc_t["ema20"][i], pc_t["ema28"][i], pc_t["atr"][i]
                if any(x is None for x in (e7, e14, e20, e28, atr_t)): continue

                # Value Zone <= 0.85 * ATR
                if min(abs(c_px - e14), abs(c_px - e20)) > atr_t * 0.85: continue

                # Strong candle & Reclaim EMA7
                rng = max(h_px - l_px, c_px * 0.0001)
                if d == "LONG":
                    if not (c_px > o_px and (c_px - l_px) / rng >= 0.60 and c_px >= e7 and l_px >= pc_t["kl"]["l"][i - 1] * 0.999):
                        continue
                else:
                    if not (c_px < o_px and (h_px - c_px) / rng >= 0.60 and c_px <= e7 and h_px <= pc_t["kl"]["h"][i - 1] * 1.001):
                        continue

                # Hitung SL 1.3x ATR (0.8% - 1.8%) & VALIDASI WAJIB DI LUAR EMA28
                sl_pct = max(0.008, min(0.018, (atr_t * 1.3) / c_px))
                sl_px = c_px * (1.0 - sl_pct) if d == "LONG" else c_px * (1.0 + sl_pct)

                # SYARAT USER: SL TIDAK BOLEH MENYENTUH AREA EMA (HARUS DI LUAR EMA28)
                if d == "LONG" and sl_px >= e28: continue
                if d == "SHORT" and sl_px <= e28: continue

                tp_px = c_px * (1.0 + sl_pct * 1.65) if d == "LONG" else c_px * (1.0 - sl_pct * 1.65)
                q_pow = (adx1 * er1) / max(chop1, 1.0) * 100.0
                candidates.append({"sym": sym, "d": d, "entry": c_px, "sl": sl_px, "tp": tp_px, "score": q_pow})

            else:
                # --- MINI SWING FUTURES (ADAPTASI SIMETRIS LONG & SHORT) ---
                e20_4 = pc_4h["ema20"][i4]
                e50_4 = pc_4h["ema50"][i4]
                atr_4 = pc_4h["atr"][i4]
                if any(x is None for x in (e20_4, e50_4, atr_4)): continue
                c4 = pc_4h["kl"]["c"][i4]
                atr_4_pct = atr_4 / max(c4, 1e-9)
                if not (0.013 <= atr_4_pct <= 0.045): continue

                # Kompas Rezim BTC 4H
                ib4 = bisect.bisect_right(btc_4h["kl"]["t"], ts) - 1
                if ib4 < 55 or btc_4h["ema50"][ib4] is None: continue
                btc_c4, btc_e50 = btc_4h["kl"]["c"][ib4], btc_4h["ema50"][ib4]
                btc_adx, btc_pdi, btc_mdi = btc_4h["adx"][ib4], btc_4h["pdi"][ib4], btc_4h["mdi"][ib4]
                if btc_c4 > btc_e50 and btc_adx >= 20.0 and btc_pdi > btc_mdi:
                    rezim = "BULLISH"
                elif btc_c4 < btc_e50 and btc_adx >= 20.0 and btc_mdi > btc_pdi:
                    rezim = "BEARISH"
                else:
                    rezim = "SIDEWAYS"

                # Arah yang diizinkan (Bullish->LONG, Bearish->SHORT, Sideways->Keduanya)
                rsi4 = pc_4h["rsi"][i4]
                d = None
                if rezim in ("BULLISH", "SIDEWAYS") and c4 >= e50_4 * 0.985 and (38.0 <= rsi4 <= 60.0) and abs(c4 - e20_4) / c4 <= 0.024:
                    d = "LONG"
                elif rezim in ("BEARISH", "SIDEWAYS") and c4 <= e50_4 * 1.015 and (40.0 <= rsi4 <= 62.0) and abs(c4 - e20_4) / c4 <= 0.024:
                    d = "SHORT"
                if not d: continue

                # Trigger di TF uji (15m / 30m / 1H): minimal 2/4 poin konfirmasi Mini Swing
                e9_t, e20_t = pc_t["ema9"][i], pc_t["ema20"][i]
                if e9_t is None or e20_t is None: continue
                rsi_t, rsi_prev = pc_t["rsi"][i], pc_t["rsi"][i - 1]
                avg_v = sum(pc_t["kl"]["v"][i - 20:i]) / 20.0
                vol_ok = pc_t["kl"]["v"][i] >= avg_v * 1.05
                rng = max(h_px - l_px, 1e-9)

                if d == "LONG":
                    reclaim = (c_px > e9_t) or (c_px > e20_t)
                    wick = ((min(o_px, c_px) - l_px) / rng >= 0.40) or (c_px > o_px and pc_t["kl"]["c"][i - 1] < pc_t["kl"]["o"][i - 1] and c_px >= pc_t["kl"]["o"][i - 1])
                    rsi_ok = (rsi_t > rsi_prev) and (rsi_t <= 68.0)
                else:
                    reclaim = (c_px < e9_t) or (c_px < e20_t)
                    wick = ((h_px - max(o_px, c_px)) / rng >= 0.40) or (c_px < o_px and pc_t["kl"]["c"][i - 1] > pc_t["kl"]["o"][i - 1] and c_px <= pc_t["kl"]["o"][i - 1])
                    rsi_ok = (rsi_t < rsi_prev) and (rsi_t >= 32.0)

                trig_score = int(reclaim) + int(wick) + int(rsi_ok) + int(vol_ok)
                if trig_score < 2: continue

                # SL berbasis 1.20x ATR 4H (Floor 2.0%, Cap 3.2%)
                d_sl = max(0.020, min(0.032, (1.20 * atr_4) / c_px))
                sl_px = c_px * (1.0 - d_sl) if d == "LONG" else c_px * (1.0 + d_sl)
                tp_px = c_px * (1.0 + d_sl * 2.0) if d == "LONG" else c_px * (1.0 - d_sl * 2.0)

                if strategy == "MSW_SR":
                    # Mode 1: S/R Struktural (Veto jika RRR ke S/R < 1.50; Front-Run TP2 saat Sideways)
                    sr_px = nearest_sr_4h(pc_4h["kl"]["h"], pc_4h["kl"]["l"], pc_4h["kl"]["c"], i4, c_px, d)
                    if sr_px > 0:
                        fr_px = (sr_px * 0.997) if d == "LONG" else (sr_px * 1.003)
                        dist_sr = ((fr_px - c_px) / c_px) if d == "LONG" else ((c_px - fr_px) / c_px)
                        if (dist_sr / d_sl) < 1.50:
                            continue  # Veto terjepit S/R
                        if rezim == "SIDEWAYS":
                            if d == "LONG" and fr_px < tp_px: tp_px = fr_px
                            if d == "SHORT" and fr_px > tp_px: tp_px = fr_px

                candidates.append({"sym": sym, "d": d, "entry": c_px, "sl": sl_px, "tp": tp_px, "score": trig_score * 10 + pc_4h["adx"][i4]})

        if not candidates:
            continue
        candidates.sort(key=lambda x: -x["score"])
        for cand in candidates:
            if len(open_pos) >= MAX_SLOTS:
                break
            sl_dist_pct = abs(cand["entry"] - cand["sl"]) / cand["entry"]
            margin_slot = (eq / float(MAX_SLOTS)) * 0.95
            max_notional = margin_slot * float(LEVERAGE)
            target_notional = (eq * RISK_PCT) / max(sl_dist_pct, 0.005)
            notional = min(target_notional, max_notional)
            if notional < MIN_ORDER_USD:
                continue
            open_pos[cand["sym"]] = {
                "d": cand["d"], "entry": cand["entry"], "sl": cand["sl"], "tp": cand["tp"], "notional": notional
            }

    tp = sum(1 for x in trades_log if x["status"] == "TP")
    sl = sum(1 for x in trades_log if x["status"] == "SL")
    tot = tp + sl
    wr = (tp / tot * 100.0) if tot > 0 else 0.0
    gw = sum(x["pnl_usd"] for x in trades_log if x["pnl_usd"] > 0)
    gl = abs(sum(x["pnl_usd"] for x in trades_log if x["pnl_usd"] < 0))
    pf = (gw / gl) if gl > 0 else 0.0
    per_week = tot / max(1.0, DAYS / 7.0)
    growth = (eq - INITIAL_CAPITAL) / INITIAL_CAPITAL * 100.0
    return {"per_week": per_week, "wr": wr, "pf": pf, "max_sl": max_sl, "max_dd": max_dd, "final_eq": eq, "growth": growth}

def main():
    end_ms = int(time.time() * 1000)
    start_ms = end_ms - DAYS * 24 * 3_600_000
    print(f"🔬 UJI 9 SKENARIO: APEX (NO-BE+SL>EMA28) vs MINI SWING FUTURES ({DAYS} Hari | Modal ${INITIAL_CAPITAL:.2f})...")

    data_by_tf = {15: {}, 30: {}, 60: {}, 240: {}}
    for sym in FETCH_COINS:
        print(f"  ⬇️ Mengambil data {sym} (15m -> Resample 30m/1H/4H)...")
        k15 = fetch_klines_15m(sym, start_ms - 60 * 14_400_000, end_ms)
        if not k15:
            continue
        for tf in (15, 30, 60, 240):
            data_by_tf[tf][sym] = precompute_tf(resample_ohlcv(k15, tf))

    scenarios = [
        ("1. Apex V3 (No BE + SL > EMA28) | 15m",        15, "APEX"),
        ("2. Apex V3 (No BE + SL > EMA28) | 30m",        30, "APEX"),
        ("3. Apex V3 (No BE + SL > EMA28) | 1H",         60, "APEX"),
        ("4. Mini Swing Futures (Mode 1: S/R File) | 15m", 15, "MSW_SR"),
        ("5. Mini Swing Futures (Mode 1: S/R File) | 30m", 30, "MSW_SR"),
        ("6. Mini Swing Futures (Mode 1: S/R File) | 1H",  60, "MSW_SR"),
        ("7. Mini Swing Futures (Mode 2: S/R ATR)  | 15m", 15, "MSW_ATR"),
        ("8. Mini Swing Futures (Mode 2: S/R ATR)  | 30m", 30, "MSW_ATR"),
        ("9. Mini Swing Futures (Mode 2: S/R ATR)  | 1H",  60, "MSW_ATR"),
    ]

    lines = [
        f"## 🔬 UJI 9 SKENARIO: APEX V3 MOD vs MINI SWING FUTURES ({DAYS} Hari | Top 7 Koin | Modal ${INITIAL_CAPITAL:.2f} | 10x | Risk 4%)",
        "",
        "| Skenario | Trd/Mgg | WR | PF | Max SL | Max DD | Saldo Akhir | Growth |",
        "| :--- | :---: | :---: | :---: | :---: | :---: | :---: | :---: |",
    ]
    for label, tf, strat in scenarios:
        s = run_strategy_sim(data_by_tf, tf, start_ms, strategy=strat)
        lines.append(
            f"| **{label}** | {s['per_week']:.1f}x | **{s['wr']:.1f}%** | **{s['pf']:.2f}** | {s['max_sl']}x | **-{s['max_dd']:.1f}%** | **${s['final_eq']:.2f}** | **{s['growth']:+.1f}%** |"
        )

    report = "\n".join(lines)
    print("\n" + report)
    summary_path = os.getenv("GITHUB_STEP_SUMMARY", "").strip()
    if summary_path:
        with open(summary_path, "a", encoding="utf-8") as f:
            f.write(report + "\n")

if __name__ == "__main__":
    main()
