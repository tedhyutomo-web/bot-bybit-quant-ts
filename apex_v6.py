# ==============================================================================
# APEX V6 — BYBIT LINEAR PERPETUAL (7-GATE CONSENSUS | 100% DETERMINISTIK)
# ==============================================================================
# Arsitektur Final Tervalidasi 4 Metode Uji (720 Hari / 2 Tahun):
# - Pool Koin     : Top 7 (NEAR, ETH, SUI, XRP, BNB, LINK, AVAX) + BTC Filter
# - Mesin Sinyal  : 7-Gate Consensus (Min 3 Gerbang Searah + Minimal 1 Trigger)
#                   (BB_1H, ST_1H, ST_4H, EMA_PB_4H, RSI_1H, RSI_4H, ZSCORE_4H)
# - Tangga Slot S1: 2 (<$30) -> 3 ($30-$49.99) -> 4 ($50-$74.99) -> 5 (>=$75)
# - Saklar 2-Lapis: < $30 (V6A) -> $30-$49.99 (V6U Unlock 2x TP) -> >= $50 (V6A)
# - Proteksi      : Leverage 10x Isolated + Tiered DD Brake (10%/15%/20%)
#                   + Streak Brake 6H (3x SL) + Realized Peak + SL Watchdog
# ==============================================================================

import os
import time
import math
import hmac
import hashlib
import json
import urllib.parse
import urllib.request
from datetime import datetime, timedelta, timezone

# ==============================================================================
# KONFIGURASI UTAMA (KOMPATIBEL PENUH DENGAN WORKFLOW V5 & DASHBOARD SHEETS)
# ==============================================================================
BYBIT_BASE = os.getenv("BYBIT_API_BASE", "https://api.bybit.com").rstrip("/")
RELAY_SECRET = os.getenv("RELAY_SECRET", "").strip()
API_KEY = os.getenv("BYBIT_API_KEY", "").strip()
API_SECRET = os.getenv("BYBIT_API_SECRET", "").strip()
SHEETS_WEBHOOK = os.getenv("GOOGLE_SHEETS_WEBHOOK_URL", "").strip()
LIVE_EXECUTION = os.getenv("ENABLE_LIVE_EXECUTION", "false").lower() == "true"

INITIAL_CAPITAL_USDT = float(os.getenv("INITIAL_CAPITAL_USDT", "14.5"))
PEAK_EQUITY_FLOOR = float(os.getenv("PEAK_EQUITY_USDT", str(INITIAL_CAPITAL_USDT)))

# Saklar 2-Lapis Recovery Unlock:
# - AUTO_30_50 (Default): <$30 = V6A | $30-$49.99 = V6U (2x TP Unlock) | >=$50 = V6A
# - ALWAYS_OFF          : Selalu V6A (All-Time Peak ketat)
# - ALWAYS_ON           : Selalu V6U (Recovery Unlock 2x TP)
RECOVERY_UNLOCK_MODE = os.getenv("RECOVERY_UNLOCK_MODE", "AUTO_30_50").strip().upper()
UNLOCK_MIN_USD = float(os.getenv("UNLOCK_MIN_USD", "30.0"))
UNLOCK_MAX_USD = float(os.getenv("UNLOCK_MAX_USD", "50.0"))
UNLOCK_TP_STREAK = 2

TOP7_COINS = ["NEARUSDT", "ETHUSDT", "SUIUSDT", "XRPUSDT", "BNBUSDT", "LINKUSDT", "AVAXUSDT"]
LEVERAGE = 10
RISK_BB_1H = 0.08
RISK_DEFAULT = 0.03
MIN_ORDER_USD = 5.0

SLOT_3_THRESHOLD = 30.0
SLOT_4_THRESHOLD = 50.0
SLOT_5_THRESHOLD = 75.0

STRATEGIES_7 = [
    ("BB_1H",     "2-Layer BB (1H)"),
    ("ST_1H",     "Supertrend 1H Aligned 4H"),
    ("ST_4H",     "Supertrend 4H Makro"),
    ("EMA_PB_4H", "EMA Trend Pullback (4H)"),
    ("RSI_1H",    "RSI Reclaim (1H)"),
    ("RSI_4H",    "RSI Reclaim (4H)"),
    ("ZSCORE_4H", "Z-Score Reversion (4H)"),
]
VALID_STRATS = {s[0] for s in STRATEGIES_7}

# ==============================================================================
# UTILITAS WAKTU & API BYBIT V5
# ==============================================================================
def now_wita_str():
    return datetime.now(timezone(timedelta(hours=8))).strftime("%Y-%m-%d %H:%M:%S WITA")

def _headers(extra=None):
    h = {"Accept": "application/json", "User-Agent": "ApexV6Live/1.0"}
    if RELAY_SECRET:
        h["x-relay-secret"] = RELAY_SECRET
    if extra:
        h.update(extra)
    return h

def bybit_public_get(path, params=None):
    qs = urllib.parse.urlencode(params or {})
    url = f"{BYBIT_BASE}{path}" + (f"?{qs}" if qs else "")
    req = urllib.request.Request(url, headers=_headers(), method="GET")
    try:
        with urllib.request.urlopen(req, timeout=15) as resp:
            j = json.loads(resp.read().decode())
            if j.get("retCode") == 0:
                return j.get("result", {})
    except Exception as e:
        print(f"⚠️ [PUBLIC GET {path}] {e}")
    return {}

def bybit_signed_req(method, path, params=None):
    if not API_KEY or not API_SECRET:
        return {"ok": False, "retCode": -1, "retMsg": "API Key/Secret kosong", "result": {}}
    params = params or {}
    ts = str(int(time.time() * 1000))
    recv = "10000"
    if method == "GET":
        payload = urllib.parse.urlencode({k: str(v) for k, v in params.items()})
        url = f"{BYBIT_BASE}{path}" + (f"?{payload}" if payload else "")
        body, extra_h = None, {}
    else:
        payload = json.dumps(params, separators=(",", ":"))
        url = f"{BYBIT_BASE}{path}"
        body, extra_h = payload.encode("utf-8"), {"Content-Type": "application/json"}

    sig = hmac.new(API_SECRET.encode(), (ts + API_KEY + recv + payload).encode(), hashlib.sha256).hexdigest()
    headers = _headers({
        "X-BAPI-API-KEY": API_KEY, "X-BAPI-TIMESTAMP": ts,
        "X-BAPI-SIGN": sig, "X-BAPI-RECV-WINDOW": recv, "X-BAPI-SIGN-TYPE": "2", **extra_h,
    })
    req = urllib.request.Request(url, data=body, headers=headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=15) as resp:
            j = json.loads(resp.read().decode())
            rc = j.get("retCode", -1)
            return {"ok": rc == 0, "retCode": rc, "retMsg": j.get("retMsg", ""), "result": j.get("result", {})}
    except Exception as e:
        return {"ok": False, "retCode": -1, "retMsg": str(e), "result": {}}

def round_step(val, step):
    if step <= 0:
        return str(val)
    dec = max(0, int(round(-math.log10(step))))
    v = math.floor(val / step + 1e-9) * step
    return f"{v:.{dec}f}"

def post_sheets(payload):
    if not SHEETS_WEBHOOK:
        return
    try:
        req = urllib.request.Request(
            SHEETS_WEBHOOK, data=json.dumps(payload).encode("utf-8"),
            headers={"Content-Type": "application/json"}, method="POST"
        )
        with urllib.request.urlopen(req, timeout=12) as resp:
            print("📤 Sheets:", resp.read().decode()[:120])
    except Exception as e:
        print(f"⚠️ Gagal POST Sheets: {e}")

# ==============================================================================
# DATA PASAR & INDIKATOR KUANTITATIF (1H & 4H CLOSED CANDLE)
# ==============================================================================
def fetch_klines(symbol, interval, limit=250):
    res = bybit_public_get("/v5/market/kline", {"category": "linear", "symbol": symbol, "interval": str(interval), "limit": limit})
    raw = res.get("list", [])
    if len(raw) < 210:
        return None
    raw = list(reversed(raw))
    return {
        "t": [int(x[0]) for x in raw], "o": [float(x[1]) for x in raw],
        "h": [float(x[2]) for x in raw], "l": [float(x[3]) for x in raw],
        "c": [float(x[4]) for x in raw],
    }

def fetch_instruments():
    res = bybit_public_get("/v5/market/instruments-info", {"category": "linear", "limit": 1000})
    out = {}
    for it in res.get("list", []):
        sym = it.get("symbol", "")
        if sym not in TOP7_COINS:
            continue
        pf, lf, lv = it.get("priceFilter", {}), it.get("lotSizeFilter", {}), it.get("leverageFilter", {})
        out[sym] = {
            "tickSize": float(pf.get("tickSize", 0.01)),
            "qtyStep": float(lf.get("qtyStep", 0.01)),
            "minQty": float(lf.get("minOrderQty", 0.01)),
            "minNotional": float(lf.get("minNotionalValue", MIN_ORDER_USD) or MIN_ORDER_USD),
            "maxLev": int(float(lv.get("maxLeverage", 25) or 25)),
        }
    return out

def fetch_tickers():
    res = bybit_public_get("/v5/market/tickers", {"category": "linear"})
    out = {}
    for t in res.get("list", []):
        sym = t.get("symbol", "")
        if sym in TOP7_COINS:
            last = float(t.get("lastPrice") or 0)
            out[sym] = {
                "last": last,
                "bid": float(t.get("bid1Price") or last),
                "ask": float(t.get("ask1Price") or last),
            }
    return out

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
    ag, al = wilder_rma(gains[1:], period), wilder_rma(losses[1:], period)
    for i in range(len(ag)):
        if ag[i] is None or al[i] is None:
            continue
        out[i + 1] = (100.0 if ag[i] > 0 else 50.0) if al[i] <= 1e-12 else 100.0 - (100.0 / (1.0 + ag[i] / al[i]))
    return out

def adx_last(h, l, c, period=14):
    tr_s, pdm_s, mdm_s = [], [], []
    for i in range(1, len(c)):
        up, dn = h[i] - h[i - 1], l[i - 1] - l[i]
        pdm_s.append(up if (up > dn and up > 0) else 0.0)
        mdm_s.append(dn if (dn > up and dn > 0) else 0.0)
        tr_s.append(max(h[i] - l[i], abs(h[i] - c[i - 1]), abs(l[i] - c[i - 1])))
    sm_tr, sm_p, sm_m = wilder_rma(tr_s, period), wilder_rma(pdm_s, period), wilder_rma(mdm_s, period)
    dx_vals = []
    for tv, pv, mv in zip(sm_tr, sm_p, sm_m):
        if tv is None or tv <= 1e-12:
            continue
        pdi, mdi = 100.0 * pv / tv, 100.0 * mv / tv
        den = pdi + mdi
        dx_vals.append(100.0 * abs(pdi - mdi) / den if den > 1e-12 else 0.0)
    adx_s = wilder_rma(dx_vals, period)
    return adx_s[-1] if (adx_s and adx_s[-1] is not None) else 0.0

def chop_last(h, l, c, period=14):
    tr_sum = sum(max(h[k] - l[k], abs(h[k] - c[k - 1]), abs(l[k] - c[k - 1])) for k in range(len(c) - period, len(c)))
    rng = max(h[-period:]) - min(l[-period:])
    return 100.0 if (rng <= 1e-12 or tr_sum <= 0) else (100.0 * math.log10(tr_sum / rng) / math.log10(period))

def er_last(c, period=10):
    direction = abs(c[-1] - c[-(period + 1)])
    vol = sum(abs(c[k] - c[k - 1]) for k in range(len(c) - period, len(c)))
    return (direction / vol) if vol > 1e-12 else 0.0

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

def compute_tf_snapshot(kl):
    # Buang candle terakhir yang masih berjalan (Zero Look-Ahead)
    t = kl["t"][:-1]
    o, h, l, c = kl["o"][:-1], kl["h"][:-1], kl["l"][:-1], kl["c"][:-1]
    ema20 = ema_series(c, 20)[-1]
    ema50 = ema_series(c, 50)[-1]
    ema200 = ema_series(c, 200)[-1]
    rsi_s = rsi_series(c, 14)
    atr = atr_series(h, l, c, 14)[-1]
    adx = adx_last(h, l, c, 14)
    chop = chop_last(h, l, c, 14)
    er = er_last(c, 10)
    quant = (adx * er) / max(chop, 1.0) * 100.0
    st_dir, st_val = supertrend_series(h, l, c, 10, 3.0)

    win20 = c[-20:]
    mid_bb = sum(win20) / 20.0
    std_bb = math.sqrt(sum((x - mid_bb) ** 2 for x in win20) / 20.0)

    win50 = c[-50:]
    mean50 = sum(win50) / 50.0
    std50 = math.sqrt(sum((x - mean50) ** 2 for x in win50) / 50.0)
    z50 = ((c[-1] - mean50) / std50) if std50 > 1e-12 else 0.0

    return {
        "t": t[-1], "o": o[-1], "h": h[-1], "l": l[-1], "c": c[-1],
        "ema20": ema20, "ema50": ema50, "ema200": ema200,
        "rsi": rsi_s[-1], "rsi_prev": rsi_s[-2],
        "atr": atr, "adx": adx, "chop": chop, "quant": quant,
        "mid_bb": mid_bb, "std_bb": std_bb,
        "up3": mid_bb + 3.0 * std_bb, "lo3": mid_bb - 3.0 * std_bb,
        "st_dir": st_dir[-1], "st_prev": st_dir[-2], "st_val": st_val[-1],
        "mean50": mean50, "z50": z50,
    }

# ==============================================================================
# EVALUATOR 7 GERBANG CONSENSUS APEX V6
# ==============================================================================
def eval_gate_2way(strat_id, d1, d4, is_new_4h, btc_crash, btc_pump):
    c1, atr1, e200_1, rsi1 = d1["c"], d1["atr"], d1["ema200"], d1["rsi"]
    c4, atr4, e200_4, rsi4 = d4["c"], d4["atr"], d4["ema200"], d4["rsi"]
    if any(x is None for x in (atr1, e200_1, atr4, e200_4)):
        return None

    mbull, mbear = (c4 > e200_4), (c4 < e200_4)
    q1, q4 = d1["quant"], d4["quant"]
    adx1, adx4 = d1["adx"], d4["adx"]

    long_s, short_s = 0.0, 0.0
    trig_l, trig_s = False, False
    sl_l = sl_s = max(atr1 * 2.5, c1 * 0.015)
    tp_rr = None

    if strat_id == "BB_1H":
        mid, std = d1["mid_bb"], d1["std_bb"]
        if mid is not None and std is not None and std > 1e-12:
            sl_l = sl_s = max(atr1 * 3.0, c1 * 0.015)
            z = (c1 - mid) / std
            if (not btc_crash) and c1 > e200_1 and c1 < mid and z < -1.0:
                long_s = q1 + abs(z) * 14.0 + max(0.0, 45.0 - rsi1) * 0.8
                trig_l = (z < -2.0 and rsi1 < 32.0)
            if (not btc_pump) and c1 < e200_1 and c1 > mid and z > 1.0:
                short_s = q1 + abs(z) * 14.0 + max(0.0, rsi1 - 55.0) * 0.8
                trig_s = (z > 2.0 and rsi1 > 68.0)

    elif strat_id == "ST_1H":
        stv = d1["st_val"]
        if stv is not None:
            sl_l = sl_s = max(abs(c1 - stv), atr1 * 1.5, c1 * 0.01)
            if d1["st_dir"] == 1 and c1 > e200_1 and mbull:
                trig_l = (d1["st_prev"] == -1)
                long_s = q1 * 1.2 + adx1 * 0.5 + (25.0 if trig_l else 6.0)
            if d1["st_dir"] == -1 and c1 < e200_1 and mbear:
                trig_s = (d1["st_prev"] == 1)
                short_s = q1 * 1.2 + adx1 * 0.5 + (25.0 if trig_s else 6.0)

    elif strat_id == "ST_4H":
        stv4 = d4["st_val"]
        if stv4 is not None:
            sl_l = sl_s = max(abs(c1 - stv4), atr4 * 1.5, c1 * 0.01)
            if d4["st_dir"] == 1 and mbull:
                trig_l = (is_new_4h and d4["st_prev"] == -1)
                long_s = q4 * 1.3 + adx4 * 0.6 + (28.0 if trig_l else 8.0)
            if d4["st_dir"] == -1 and mbear:
                trig_s = (is_new_4h and d4["st_prev"] == 1)
                short_s = q4 * 1.3 + adx4 * 0.6 + (28.0 if trig_s else 8.0)

    elif strat_id == "EMA_PB_4H":
        e20_4, e50_4 = d4["ema20"], d4["ema50"]
        if e20_4 is not None and e50_4 is not None and adx4 > 18.0:
            sl_l = sl_s = max(atr4 * 2.0, c1 * 0.012)
            tp_rr = 2.5
            if e20_4 > e50_4 > e200_4:
                trig_l = (is_new_4h and adx4 > 22.0 and d4["l"] <= e20_4 and c4 > e20_4 and c4 > d4["o"])
                dist_bonus = 15.0 if abs(c1 - e20_4) <= atr4 else 5.0
                long_s = q4 * 1.15 + adx4 * 0.6 + dist_bonus + (20.0 if trig_l else 0.0)
            if e20_4 < e50_4 < e200_4:
                trig_s = (is_new_4h and adx4 > 22.0 and d4["h"] >= e20_4 and c4 < e20_4 and c4 < d4["o"])
                dist_bonus = 15.0 if abs(c1 - e20_4) <= atr4 else 5.0
                short_s = q4 * 1.15 + adx4 * 0.6 + dist_bonus + (20.0 if trig_s else 0.0)

    elif strat_id == "RSI_1H":
        rsi1_p = d1["rsi_prev"]
        sl_l = sl_s = max(atr1 * 2.5, c1 * 0.015)
        tp_rr = 2.0
        if (not btc_crash) and c1 > e200_1 and rsi1 <= 45.0 and rsi1 >= rsi1_p:
            trig_l = (rsi1_p < 35.0 and rsi1 >= 35.0)
            long_s = q1 + (48.0 - rsi1) * 0.8 + (20.0 if trig_l else 0.0)
        if (not btc_pump) and c1 < e200_1 and rsi1 >= 55.0 and rsi1 <= rsi1_p:
            trig_s = (rsi1_p > 65.0 and rsi1 <= 65.0)
            short_s = q1 + (rsi1 - 52.0) * 0.8 + (20.0 if trig_s else 0.0)

    elif strat_id == "RSI_4H":
        rsi4_p = d4["rsi_prev"]
        sl_l = sl_s = max(atr4 * 2.5, c1 * 0.015)
        tp_rr = 2.0
        if (not btc_crash) and mbull and rsi4 <= 46.0 and rsi4 >= rsi4_p:
            trig_l = (is_new_4h and rsi4_p < 35.0 and rsi4 >= 35.0)
            long_s = q4 + (48.0 - rsi4) * 0.9 + (22.0 if trig_l else 0.0)
        if (not btc_pump) and mbear and rsi4 >= 54.0 and rsi4 <= rsi4_p:
            trig_s = (is_new_4h and rsi4_p > 65.0 and rsi4 <= 65.0)
            short_s = q4 + (rsi4 - 52.0) * 0.9 + (22.0 if trig_s else 0.0)

    elif strat_id == "ZSCORE_4H":
        z4, m50 = d4["z50"], d4["mean50"]
        if z4 is not None and m50 is not None:
            sl_l = sl_s = max(atr4 * 3.0, c1 * 0.015)
            if (not btc_crash) and mbull and c1 < m50 and z4 < -1.0:
                trig_l = (is_new_4h and z4 < -2.0)
                long_s = q4 + abs(z4) * 14.0 + (22.0 if trig_l else 0.0)
            if (not btc_pump) and mbear and c1 > m50 and z4 > 1.0:
                trig_s = (is_new_4h and z4 > 2.0)
                short_s = q4 + abs(z4) * 14.0 + (22.0 if trig_s else 0.0)

    if long_s > short_s and long_s >= 18.0:
        return {"strat": strat_id, "d": "LONG", "score": long_s, "sl_dist": sl_l, "tp_rr": tp_rr, "trigger": trig_l}
    if short_s > long_s and short_s >= 18.0:
        return {"strat": strat_id, "d": "SHORT", "score": short_s, "sl_dist": sl_s, "tp_rr": tp_rr, "trigger": trig_s}
    return None

# ==============================================================================
# AKUN, DETEKSI STRATEGI POSISI, TIERED DD BRAKE & SAKLAR 2-LAPIS (STATELESS)
# ==============================================================================
def calc_base_slots_s1(wallet_bal):
    if wallet_bal >= SLOT_5_THRESHOLD:
        return 5
    if wallet_bal >= SLOT_4_THRESHOLD:
        return 4
    if wallet_bal >= SLOT_3_THRESHOLD:
        return 3
    return 2

def is_recovery_unlock_enabled(wallet_bal):
    if RECOVERY_UNLOCK_MODE == "ALWAYS_ON":
        return True
    if RECOVERY_UNLOCK_MODE == "ALWAYS_OFF":
        return False
    # Default AUTO_30_50: < $30 V6A | $30-$49.99 (3 Slot) V6U | >= $50 kembali V6A
    return (UNLOCK_MIN_USD <= wallet_bal < UNLOCK_MAX_USD)

def parse_strat_from_link_id(lid):
    lid = str(lid or "")
    if lid.startswith("V6_"):
        for s in VALID_STRATS:
            if f"V6_{s}_" in lid:
                return s
    # Kompatibilitas handover posisi warisan APEX V5
    if lid.startswith("M1_"):
        return "BB_1H"
    if lid.startswith("M2_"):
        return "ST_1H"
    return None

def get_wallet():
    r = bybit_signed_req("GET", "/v5/account/wallet-balance", {"accountType": "UNIFIED", "coin": "USDT"})
    if not r["ok"] or not r["result"].get("list"):
        return {"equity": INITIAL_CAPITAL_USDT, "walletBalance": INITIAL_CAPITAL_USDT, "available": INITIAL_CAPITAL_USDT}
    acct = r["result"]["list"][0]
    usdt = next((c for c in acct.get("coin", []) if c.get("coin") == "USDT"), {})
    wb = float(usdt.get("walletBalance") or INITIAL_CAPITAL_USDT)
    eq = float(usdt.get("equity") or wb)
    av = float(acct.get("totalAvailableBalance") or wb)
    return {
        "equity": eq if eq > 0 else INITIAL_CAPITAL_USDT,
        "walletBalance": wb if wb > 0 else INITIAL_CAPITAL_USDT,
        "available": max(0.0, av),
    }

def get_positions_and_orders():
    rp = bybit_signed_req("GET", "/v5/position/list", {"category": "linear", "settleCoin": "USDT"})
    ro = bybit_signed_req("GET", "/v5/order/realtime", {"category": "linear", "settleCoin": "USDT"})
    rh = bybit_signed_req("GET", "/v5/order/history", {"category": "linear", "orderStatus": "Filled", "limit": 50})

    orders = ro["result"].get("list", []) if ro["ok"] else []
    hist = rh["result"].get("list", []) if rh["ok"] else []

    strat_map = {}
    for o in hist:
        sym = o.get("symbol", "")
        if sym and sym not in strat_map:
            st = parse_strat_from_link_id(o.get("orderLinkId"))
            if st:
                strat_map[sym] = st

    positions = []
    if rp["ok"]:
        for p in rp["result"].get("list", []):
            sz = float(p.get("size") or 0)
            if sz > 0 and p.get("side") != "None":
                sym = p["symbol"]
                eng = strat_map.get(sym)
                if not eng:
                    for o in orders:
                        if o.get("symbol") == sym:
                            eng = parse_strat_from_link_id(o.get("orderLinkId"))
                            if eng:
                                break
                positions.append({
                    "symbol": sym, "side": p["side"], "dir": "LONG" if p["side"] == "Buy" else "SHORT",
                    "size": sz, "avgPrice": float(p.get("avgPrice") or 0),
                    "markPrice": float(p.get("markPrice") or 0),
                    "unrealisedPnl": float(p.get("unrealisedPnl") or 0),
                    "stopLoss": float(p.get("stopLoss") or 0),
                    "engine": eng or "ST_1H",
                })
    return positions, orders

def get_perf_and_risk_state(wallet_bal, base_slots):
    """
    Rekonstruksi penuh secara stateless dari riwayat closed-pnl Bybit (Realized Balance):
    - Peak Equity (All-Time Peak) -> bebas bug Phantom Peak!
    - Current SL Streak & Cooldown 6 Jam (jika >= 3x SL beruntun)
    - Current TP Streak & Recovery Unlock (aktif hanya di zona $30-$49.99 / AUTO_30_50)
    """
    r = bybit_signed_req("GET", "/v5/position/closed-pnl", {"category": "linear", "limit": 50})
    lst = r["result"].get("list", []) if r["ok"] else []
    rh = bybit_signed_req("GET", "/v5/order/history", {"category": "linear", "orderStatus": "Filled", "limit": 50})
    eng_entries = []
    for o in (rh["result"].get("list", []) if rh["ok"] else []):
        st = parse_strat_from_link_id(o.get("orderLinkId"))
        if st:
            eng_entries.append({"sym": o.get("symbol", ""), "ts": int(o.get("createdTime") or 0), "eng": st})

    # Rekonstruksi puncak saldo terealisasi mundur dari walletBalance sekarang
    peak = max(PEAK_EQUITY_FLOOR, wallet_bal)
    sim_wb = wallet_bal
    wins, losses, recent_trades = 0, 0, []
    for it in lst:
        pnl = float(it.get("closedPnl") or 0)
        sim_wb -= pnl
        if sim_wb > peak:
            peak = sim_wb
        if pnl > 0:
            wins += 1
        elif pnl < 0:
            losses += 1
        sym = it.get("symbol", "")
        ts = int(it.get("updatedTime") or it.get("createdTime") or 0)
        recent_trades.append({
            "tradeId": str(it.get("orderId") or f"{sym}_{ts}"),
            "timestampMs": ts, "symbol": sym,
            "side": "LONG" if it.get("side") == "Sell" else "SHORT",
            "status": "TP" if pnl > 0 else "SL",
            "engine": next((e["eng"] for e in eng_entries if e["sym"] == sym and e["ts"] <= ts), "-"),
            "entryPrice": float(it.get("avgEntryPrice") or 0),
            "exitPrice": float(it.get("avgExitPrice") or 0),
            "qty": float(it.get("closedSize") or it.get("qty") or 0),
            "closedPnl": pnl,
        })

    # Hitung streak terkini (lst dari Bybit terurut terbaru -> terlama)
    cur_sl, cur_tp = 0, 0
    last_sl_ts = 0
    for it in lst:
        pnl = float(it.get("closedPnl") or 0)
        ts = int(it.get("updatedTime") or it.get("createdTime") or 0)
        if pnl < 0:
            if cur_tp > 0:
                break
            cur_sl += 1
            if last_sl_ts == 0:
                last_sl_ts = ts
        elif pnl > 0:
            if cur_sl > 0:
                break
            cur_tp += 1

    now_ms = int(time.time() * 1000)
    cooldown_active = (cur_sl >= 3) and ((now_ms - last_sl_ts) < 6 * 3_600_000)
    streak_half_risk = (cur_sl >= 3)

    dd_pct = max(0.0, (peak - wallet_bal) / peak) if peak > 0 else 0.0
    unlock_allowed = is_recovery_unlock_enabled(wallet_bal)
    recovery_unlocked = unlock_allowed and (dd_pct >= 0.10) and (cur_tp >= UNLOCK_TP_STREAK)

    # Tiered DD Brake (V6A vs V6U)
    allowed_slots = base_slots
    risk_mult = 1.0
    if dd_pct >= 0.20:
        if recovery_unlocked:
            risk_mult, allowed_slots = 0.65, min(base_slots, 2)
        else:
            risk_mult, allowed_slots = 0.35, 1
    elif dd_pct >= 0.15:
        if recovery_unlocked:
            risk_mult, allowed_slots = 0.75, base_slots
        else:
            risk_mult, allowed_slots = 0.50, 1
    elif dd_pct >= 0.10:
        risk_mult = 0.85 if recovery_unlocked else 0.70

    if streak_half_risk:
        risk_mult = min(risk_mult, 0.50)

    tot = wins + losses
    return {
        "peak": peak, "dd_pct": dd_pct,
        "unlock_mode_active": "V6U" if unlock_allowed else "V6A",
        "recovery_unlocked": recovery_unlocked,
        "cur_sl": cur_sl, "cur_tp": cur_tp,
        "cooldown_active": cooldown_active,
        "streak_half_risk": streak_half_risk,
        "allowed_slots": allowed_slots,
        "risk_mult": risk_mult,
        "wins": wins, "losses": losses, "wr": (wins / tot * 100.0) if tot > 0 else 0.0,
        "recentTrades": list(reversed(recent_trades)),
    }

# ==============================================================================
# EKSEKUSI ORDER BYBIT V5 (ANTI-HAPUS SL & SL WATCHDOG)
# ==============================================================================
def cancel_order(sym, oid):
    if not LIVE_EXECUTION:
        return True
    return bybit_signed_req("POST", "/v5/order/cancel", {"category": "linear", "symbol": sym, "orderId": oid})["ok"]

def close_market_reduce(sym, pos_dir, qty_str, tag):
    side = "Sell" if pos_dir == "LONG" else "Buy"
    if not LIVE_EXECUTION:
        return True, f"🧪 [DRY-RUN CLOSE {tag}] {side} {sym} Qty:{qty_str}"
    r = bybit_signed_req("POST", "/v5/order/create", {
        "category": "linear", "symbol": sym, "side": side, "orderType": "Market",
        "qty": qty_str, "reduceOnly": True, "orderLinkId": f"{tag}_{int(time.time()*1000)}",
    })
    return r["ok"], (f"✅ [CLOSE {tag}] {sym} Qty:{qty_str}" if r["ok"] else f"⚠️ [GAGAL CLOSE {tag}] {sym}: {r['retMsg']}")

def ensure_position_sl(pos, md, inst):
    """SL WATCHDOG: Pastikan tidak ada posisi terbuka tanpa Hard SL di server Bybit."""
    if pos["stopLoss"] > 0:
        return None
    sym, d, avg_px = pos["symbol"], pos["dir"], pos["avgPrice"]
    atr1 = md["1H"]["atr"] or (avg_px * 0.015)
    eff_sl = min(max(atr1 * 3.0, avg_px * 0.015), avg_px * (0.80 / float(LEVERAGE)))
    sl_px = (avg_px - eff_sl) if d == "LONG" else (avg_px + eff_sl)
    mp = pos["markPrice"]
    if d == "LONG" and sl_px >= mp:
        sl_px = mp * 0.992
    elif d == "SHORT" and sl_px <= mp:
        sl_px = mp * 1.008
    sl_str = round_step(sl_px, inst["tickSize"])
    if not LIVE_EXECUTION:
        return f"🛡️ [DRY-RUN SL WATCHDOG] Pasang ulang SL {sym} @ {sl_str}"
    r = bybit_signed_req("POST", "/v5/position/trading-stop", {
        "category": "linear", "symbol": sym, "stopLoss": sl_str, "tpslMode": "Full", "positionIdx": 0
    })
    return f"🛡️ [SL WATCHDOG] Pulihkan SL {sym} @ {sl_str}" if r["ok"] else f"⚠️ [GAGAL SL WATCHDOG] {sym}: {r['retMsg']}"

def place_tp_postonly(sym, strat_id, pos_dir, qty_str, tp_px, ticker, inst):
    side = "Sell" if pos_dir == "LONG" else "Buy"
    if (pos_dir == "LONG" and ticker["bid"] >= tp_px) or (pos_dir == "SHORT" and ticker["ask"] <= tp_px):
        _, msg = close_market_reduce(sym, pos_dir, qty_str, f"V6_TPM_{strat_id}")
        return msg
    px_str = round_step(tp_px, inst["tickSize"])
    link_id = f"V6_TP_{strat_id}_{int(time.time()*1000)}"
    if not LIVE_EXECUTION:
        return f"🧪 [DRY-RUN TP {strat_id}] {side} {sym} @ {px_str} (Qty:{qty_str} PostOnly)"
    payload = {
        "category": "linear", "symbol": sym, "side": side, "orderType": "Limit",
        "qty": qty_str, "price": px_str, "timeInForce": "PostOnly", "reduceOnly": True,
        "orderLinkId": link_id,
    }
    r = bybit_signed_req("POST", "/v5/order/create", payload)
    if r["ok"]:
        return f"🎯 [TP POSTONLY {strat_id}] {sym} @ {px_str} Qty:{qty_str}"
    payload["timeInForce"] = "GTC"
    payload["orderLinkId"] = f"V6_TPG_{strat_id}_{int(time.time()*1000)}"
    r2 = bybit_signed_req("POST", "/v5/order/create", payload)
    return f"🎯 [TP GTC {strat_id}] {sym} @ {px_str} Qty:{qty_str}" if r2["ok"] else f"⚠️ [GAGAL TP {strat_id}] {sym}: {r2['retMsg']}"

def manage_active_positions(positions, orders, market_data, tickers, instruments):
    logs, has_action = [], False
    held_syms = {p["symbol"] for p in positions}

    # 1. Bersihkan order yatim (HANYA limit order milik bot, BUKAN stopOrderType)
    for o in orders:
        sym = o.get("symbol", "")
        lid = str(o.get("orderLinkId") or "")
        is_stop = bool(o.get("stopOrderType"))
        if (not is_stop) and sym in TOP7_COINS and sym not in held_syms and lid.startswith(("V6_", "M1_", "M2_")):
            if cancel_order(sym, o["orderId"]):
                logs.append(f"🧹 [CLEAN ORPHAN] Batal order sisa {sym} ({lid})")
                has_action = True

    # 2. Kawal setiap posisi aktif sesuai gerbang asalnya
    for pos in positions:
        sym, eng, d = pos["symbol"], pos["engine"], pos["dir"]
        md = market_data.get(sym)
        inst = instruments.get(sym)
        if not md or not inst:
            logs.append(f"📌 [EXTERNAL] {sym} {d} | Qty:{pos['size']} | PnL:${pos['unrealisedPnl']:+.2f}")
            continue

        # SL Watchdog: pulihkan SL jika sempat hilang
        wd_msg = ensure_position_sl(pos, md, inst)
        if wd_msg:
            logs.append(wd_msg)
            has_action = True

        qty_str = round_step(pos["size"], inst["qtyStep"])
        pnl_pct = ((pos["markPrice"] - pos["avgPrice"]) / pos["avgPrice"] * 100.0) if d == "LONG" else ((pos["avgPrice"] - pos["markPrice"]) / pos["avgPrice"] * 100.0)
        logs.append(f"📌 [{eng}] {sym} {d} | Qty:{qty_str} | PnL:{pnl_pct:+.2f}% (${pos['unrealisedPnl']:+.2f}) | SL:{pos['stopLoss']}")

        # Filter ketat: HANYA tangkap Limit TP milik bot (TIDAK PERNAH sentuh SL!)
        tp_orders = [
            o for o in orders
            if o.get("symbol") == sym
            and o.get("reduceOnly")
            and not o.get("stopOrderType")
            and str(o.get("orderLinkId") or "").startswith(("V6_TP_", "V6_TPG_", "M1_TP"))
        ]

        if eng in ("BB_1H", "ZSCORE_4H"):
            target_px = md["1H"]["mid_bb"] if eng == "BB_1H" else md["4H"]["mean50"]
            if target_px is None:
                continue
            need_replace = True
            if len(tp_orders) == 1:
                cur_px = float(tp_orders[0].get("price") or 0)
                cur_qty = float(tp_orders[0].get("qty") or 0)
                if cur_px > 0 and abs(cur_px - target_px) / target_px < 0.002 and abs(cur_qty - pos["size"]) <= inst["qtyStep"]:
                    need_replace = False
            if need_replace:
                for o in tp_orders:
                    cancel_order(sym, o["orderId"])
                logs.append(place_tp_postonly(sym, eng, d, qty_str, target_px, tickers[sym], inst))
                has_action = True

        elif eng == "ST_1H":
            st_flip = (d == "LONG" and md["1H"]["st_dir"] == -1) or (d == "SHORT" and md["1H"]["st_dir"] == 1)
            if st_flip:
                ok, msg = close_market_reduce(sym, d, qty_str, "V6_EXIT_ST1H")
                logs.append(msg)
                if ok:
                    has_action = True

        elif eng == "ST_4H":
            if md["is_new_4h"]:
                st4_flip = (d == "LONG" and md["4H"]["st_dir"] == -1) or (d == "SHORT" and md["4H"]["st_dir"] == 1)
                if st4_flip:
                    ok, msg = close_market_reduce(sym, d, qty_str, "V6_EXIT_ST4H")
                    logs.append(msg)
                    if ok:
                        has_action = True

    return logs, has_action

def setup_margin_and_lev(sym, lev):
    if not LIVE_EXECUTION:
        return
    bybit_signed_req("POST", "/v5/account/set-margin-mode", {"setMarginMode": "ISOLATED_MARGIN"})
    bybit_signed_req("POST", "/v5/position/set-leverage", {
        "category": "linear", "symbol": sym, "buyLeverage": str(lev), "sellLeverage": str(lev)
    })

def execute_v6_entry(cand, wallet_bal, available, base_slots, risk_mult, md, inst, ticker):
    sym, gate = cand["sym"], cand["gate"]
    strat_id, d, sl_dist, tp_rr = gate["strat"], gate["d"], gate["sl_dist"], gate["tp_rr"]
    px = ticker["last"]

    eff_lev = min(LEVERAGE, inst["maxLev"])
    risk_pct = RISK_BB_1H if strat_id == "BB_1H" else RISK_DEFAULT
    margin_per_slot = min((wallet_bal / float(base_slots)) * 0.95, available * 0.90)
    coin_min_notional = max(inst["minNotional"], inst["minQty"] * px)
    max_notional = margin_per_slot * float(eff_lev)
    if max_notional < coin_min_notional:
        return False, f"⏭️ [SKIP {strat_id}] {sym} margin slot tidak cukup untuk min order"

    liq_dist = px * (0.85 / float(eff_lev))
    eff_sl = min(sl_dist, liq_dist)
    target_notional = (wallet_bal * risk_pct * risk_mult) / max(eff_sl / px, 0.005)
    notional = max(coin_min_notional, min(target_notional, max_notional))

    sl_px = (px - eff_sl) if d == "LONG" else (px + eff_sl)
    sl_str = round_step(sl_px, inst["tickSize"])
    side = "Buy" if d == "LONG" else "Sell"

    # Khusus BB_1H -> 2-Layer Scaled (L1 50% Market + L2 50% PostOnly BB 3.0)
    if strat_id == "BB_1H":
        l1_notional = max(coin_min_notional, notional * 0.5)
        l2_notional = max(0.0, notional - l1_notional)
        q1 = max(inst["minQty"], math.floor((l1_notional / px) / inst["qtyStep"]) * inst["qtyStep"])
        q1_str = round_step(q1, inst["qtyStep"])
        l2_px = md["1H"]["lo3"] if d == "LONG" else md["1H"]["up3"]
        tp_px = md["1H"]["mid_bb"]

        if not LIVE_EXECUTION:
            return True, f"🧪 [DRY-RUN V6 {strat_id}] {d} {sym} ({cand['votes']}/7) L1 Qty:{q1_str} | SL:{sl_str} | TP:{round_step(tp_px, inst['tickSize'])}"

        setup_margin_and_lev(sym, eff_lev)
        r1 = bybit_signed_req("POST", "/v5/order/create", {
            "category": "linear", "symbol": sym, "side": side, "orderType": "Market",
            "qty": q1_str, "stopLoss": sl_str, "tpslMode": "Full",
            "orderLinkId": f"V6_{strat_id}_L1_{int(time.time()*1000)}",
        })
        if not r1["ok"]:
            return False, f"⚠️ [GAGAL {strat_id}] {sym}: {r1['retMsg']}"
        time.sleep(0.5)

        l2_valid = (d == "LONG" and sl_px < l2_px < ticker["bid"]) or (d == "SHORT" and ticker["ask"] < l2_px < sl_px)
        l2_note = "L2_Skip"
        if l2_valid and l2_notional >= coin_min_notional:
            q2 = max(inst["minQty"], math.floor((l2_notional / l2_px) / inst["qtyStep"]) * inst["qtyStep"])
            r2 = bybit_signed_req("POST", "/v5/order/create", {
                "category": "linear", "symbol": sym, "side": side, "orderType": "Limit",
                "qty": round_step(q2, inst["qtyStep"]), "price": round_step(l2_px, inst["tickSize"]),
                "timeInForce": "PostOnly", "orderLinkId": f"V6_{strat_id}_L2_{int(time.time()*1000)}",
            })
            if r2["ok"]:
                l2_note = f"L2@{round_step(l2_px, inst['tickSize'])}"
        place_tp_postonly(sym, strat_id, d, q1_str, tp_px, ticker, inst)
        return True, f"🚀 [LIVE V6 {strat_id}] {d} {sym} ({cand['votes']}/7) Qty:{q1_str} ({eff_lev}x) | SL:{sl_str} | {l2_note}"

    # 6 Gerbang Lainnya (ST_1H, ST_4H, EMA_PB_4H, RSI_1H, RSI_4H, ZSCORE_4H)
    q = max(inst["minQty"], math.floor((notional / px) / inst["qtyStep"]) * inst["qtyStep"])
    q_str = round_step(q, inst["qtyStep"])
    tp_px = None
    if tp_rr is not None:
        tp_px = (px + eff_sl * tp_rr) if d == "LONG" else (px - eff_sl * tp_rr)
    elif strat_id == "ZSCORE_4H":
        tp_px = md["4H"]["mean50"]

    if not LIVE_EXECUTION:
        tp_info = f" | TP:{round_step(tp_px, inst['tickSize'])}" if tp_px else " | TP:ST_FLIP"
        return True, f"🧪 [DRY-RUN V6 {strat_id}] {d} {sym} ({cand['votes']}/7) Qty:{q_str} (~${q*px:.2f}, {eff_lev}x) | SL:{sl_str}{tp_info}"

    setup_margin_and_lev(sym, eff_lev)
    r = bybit_signed_req("POST", "/v5/order/create", {
        "category": "linear", "symbol": sym, "side": side, "orderType": "Market",
        "qty": q_str, "stopLoss": sl_str, "tpslMode": "Full",
        "orderLinkId": f"V6_{strat_id}_L1_{int(time.time()*1000)}",
    })
    if not r["ok"]:
        return False, f"⚠️ [GAGAL {strat_id}] {sym}: {r['retMsg']}"
    time.sleep(0.4)
    if tp_px is not None:
        place_tp_postonly(sym, strat_id, d, q_str, tp_px, ticker, inst)
    return True, f"⚡ [LIVE V6 {strat_id}] {d} {sym} ({cand['votes']}/7) Qty:{q_str} ({eff_lev}x) | SL:{sl_str}"

# ==============================================================================
# PROGRAM UTAMA
# ==============================================================================
def main():
    print(f"🤖 APEX V6 (7-GATE CONSENSUS) | Mode: {'LIVE' if LIVE_EXECUTION else 'DRY-RUN'} | {now_wita_str()}")
    instruments = fetch_instruments()
    tickers = fetch_tickers()
    wallet = get_wallet()
    wb = wallet["walletBalance"]
    base_slots = calc_base_slots_s1(wb)
    risk = get_perf_and_risk_state(wb, base_slots)
    positions, orders = get_positions_and_orders()

    # 1. Tarik Data BTC (Rem Crash/Pump 4J >= 2.5%) & Top 7 Koin (1H & 4H Closed)
    btc_1h = fetch_klines("BTCUSDT", 60, 250)
    btc_crash, btc_pump, btc_chg = False, False, 0.0
    if btc_1h and len(btc_1h["c"]) >= 7:
        bc = btc_1h["c"][:-1]
        btc_chg = (bc[-1] - bc[-5]) / bc[-5]
        btc_crash, btc_pump = (btc_chg <= -0.025), (btc_chg >= 0.025)

    market_data = {}
    for sym in TOP7_COINS:
        k1 = fetch_klines(sym, 60, 250)
        k4 = fetch_klines(sym, 240, 250)
        if not k1 or not k4:
            continue
        d1 = compute_tf_snapshot(k1)
        d4 = compute_tf_snapshot(k4)
        # Candle 4H baru saja tutup bersamaan dengan candle 1H terakhir
        is_new_4h = (d1["t"] + 3_600_000) == (d4["t"] + 14_400_000)
        market_data[sym] = {"1H": d1, "4H": d4, "is_new_4h": is_new_4h}
        time.sleep(0.05)

    # 2. Kawal Posisi Aktif, Pulihkan SL Hilang, & Bersihkan Order Yatim
    exec_logs, has_action = manage_active_positions(positions, orders, market_data, tickers, instruments)
    if risk["recentTrades"]:
        post_sheets({"action": "SYNC_TRADES", "trades": risk["recentTrades"]})

    # 3. Scan Konsensus 7-Gate (Min 3 Gerbang Searah + Minimal 1 Trigger)
    held_syms = {p["symbol"] for p in positions}
    candidates = []
    scan_rows = []
    for sym, md in market_data.items():
        d1, d4 = md["1H"], md["4H"]
        long_v, short_v = [], []
        for sid, _ in STRATEGIES_7:
            v = eval_gate_2way(sid, d1, d4, md["is_new_4h"], btc_crash, btc_pump)
            if not v:
                continue
            (long_v if v["d"] == "LONG" else short_v).append(v)

        win_v, dir_str = None, "WAIT"
        sum_l = sum(x["score"] for x in long_v)
        sum_s = sum(x["score"] for x in short_v)
        if len(long_v) >= 3 and (len(long_v) > len(short_v) or (len(long_v) == len(short_v) and sum_l > sum_s)):
            if any(x["trigger"] for x in long_v):
                win_v, dir_str = long_v, f"LONG ({len(long_v)}/7)"
        elif len(short_v) >= 3 and (len(short_v) > len(long_v) or (len(short_v) == len(long_v) and sum_s > sum_l)):
            if any(x["trigger"] for x in short_v):
                win_v, dir_str = short_v, f"SHORT ({len(short_v)}/7)"

        scan_rows.append((sym, d1["c"], d1["rsi"], d1["st_dir"], len(long_v), len(short_v), "HOLD" if sym in held_syms else dir_str))

        if win_v and sym not in held_syms and sym in instruments and sym in tickers:
            win_v.sort(key=lambda x: -x["score"])
            candidates.append({
                "sym": sym, "total_score": sum(x["score"] for x in win_v),
                "votes": len(win_v), "gate": win_v[0],
            })

    # 4. Eksekusi Kandidat Terbaik Sesuai Jatah Slot & Rem Risiko
    if risk["cooldown_active"]:
        exec_logs.append(f"🧊 [STREAK BRAKE 6H] Entry ditunda (SL beruntun: {risk['cur_sl']}x)")
    elif wb >= 2.0 and len(held_syms) < risk["allowed_slots"]:
        candidates.sort(key=lambda x: -x["total_score"])
        free_avail = wallet["available"]
        for cand in candidates:
            if len(held_syms) >= risk["allowed_slots"]:
                break
            ok, msg = execute_v6_entry(
                cand, wb, free_avail, base_slots, risk["risk_mult"],
                market_data[cand["sym"]], instruments[cand["sym"]], tickers[cand["sym"]]
            )
            exec_logs.append(msg)
            if ok:
                held_syms.add(cand["sym"])
                has_action = True
                free_avail = max(0.0, free_avail - (wb / float(base_slots)))

    # 5. Output Log, GitHub Summary & Sync Google Sheets
    mode_tag = f"{risk['unlock_mode_active']}" + (" (UNLOCKED)" if risk["recovery_unlocked"] else "")
    brake_str = f"Risk {risk['risk_mult']:.2f}x | DD -{risk['dd_pct']*100:.1f}% | Mode {mode_tag}"
    btc_str = "CRASH BLOCK" if btc_crash else ("PUMP BLOCK" if btc_pump else f"AMAN ({btc_chg*100:+.2f}%)")
    print(f"💰 Wallet: ${wb:.2f} (Eq: ${wallet['equity']:.2f} | Peak: ${risk['peak']:.2f}) | Slot: {len(held_syms)}/{risk['allowed_slots']} (Base {base_slots}) | {brake_str} | BTC 4H: {btc_str}")
    for l in exec_logs:
        print(" ", l)

    summary_path = os.getenv("GITHUB_STEP_SUMMARY", "").strip()
    if summary_path:
        lines = [
            f"### 🤖 APEX V6 — 7-GATE CONSENSUS ({now_wita_str()})",
            f"- **Wallet (Realized):** `${wb:.2f}` (Eq: `${wallet['equity']:.2f}` | Free: `${wallet['available']:.2f}` | Peak: `${risk['peak']:.2f}`) | **WR (50 Trd):** `{risk['wr']:.1f}%` (`{risk['wins']}W/{risk['losses']}L`)",
            f"- **Slot S1:** `{len(held_syms)}/{risk['allowed_slots']}` (Base `{base_slots}`) | **Rem Risiko:** `{brake_str}` | **Streak:** `{risk['cur_tp']}W / {risk['cur_sl']}L` | **BTC 4H:** `{btc_str}`",
            "", "| Pair | Close 1H | RSI 14 | ST-1H | Vote L/S | Status |",
            "| :--- | :---: | :---: | :---: | :---: | :---: |",
            *[
                f"| {s} | {c:.4f} | {r:.1f} | {'BULL' if st==1 else 'BEAR'} | `{vl}L / {vs}S` | **{st_txt}** |"
                for s, c, r, st, vl, vs, st_txt in scan_rows
            ],
            "", "#### ⚡ Log Aksi", *[f"- {l}" for l in (exec_logs or ["Tidak ada aksi baru"])], "\n",
        ]
        with open(summary_path, "a", encoding="utf-8") as f:
            f.write("\n".join(lines))

    live_pos, _ = get_positions_and_orders() if has_action else (positions, orders)
    live_wal = get_wallet() if has_action else wallet
    live_wb = live_wal["walletBalance"]
    live_base_slots = calc_base_slots_s1(live_wb)
    live_risk = get_perf_and_risk_state(live_wb, live_base_slots) if has_action else risk

    post_sheets({
        "action": "SYNC_LIVE",
        "tanggal": now_wita_str(),
        "mode_data": "LIVE" if LIVE_EXECUTION else "DRY-RUN",
        "equity": round(live_wal["equity"], 2),
        "wallet_realized": round(live_wb, 2),
        "available": round(live_wal["available"], 2),
        "peak_balance": round(live_risk["peak"], 2),
        "dd_pct": round(live_risk["dd_pct"] * 100.0, 2),
        "risk_mult": live_risk["risk_mult"],
        "unlock_mode": live_risk["unlock_mode_active"],
        "recovery_unlocked": live_risk["recovery_unlocked"],
        "base_slots": live_base_slots,
        "allowed_slots": live_risk["allowed_slots"],
        "cur_sl": live_risk["cur_sl"],
        "cur_tp": live_risk["cur_tp"],
        "streak_brake_6h": live_risk["cooldown_active"],
        "btc_4h_status": "CRASH BLOCK" if btc_crash else ("PUMP BLOCK" if btc_pump else "AMAN"),
        "btc_4h_chg": round(btc_chg * 100.0, 2),
        "positions": live_pos,
    })

if __name__ == "__main__":
    main()
