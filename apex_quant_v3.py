# ==============================================================================
# APEX QUANT FUTURES V3 — BYBIT LINEAR PERPETUAL (100% DETERMINISTIK)
# ==============================================================================
# Arsitektur Asli 4 Lapisan (Zero Filter Stacking, Zero RelVol Hard-Gate):
# 1. KOMPAS & REZIM (4H EMA20 + 1H EMA50 Live Check): EMA Sejati, Wilder ADX/ATR/RSI,
#    Choppiness Index (CHOP14), & Kaufman Efficiency Ratio (ER10).
#    -> BULL_TREND (Hanya LONG + Relative Strength > BTC)
#    -> BEAR_TREND (Hanya SHORT + Relative Weakness < BTC)
#    -> CHOPPY (100% Cash is King)
# 2. ENTRY 2-ARAH SIMETRIS: 4 Hard Gate (Rezim, Value Zone <= 0.85*ATR,
#    Anti-Falling Knife 15M/5M, Net RRR >= 1.5) + Soft Scoring 0-100 (Min 75).
# 3. PROTEKSI MODAL: Anti-Distorsi Min-Order (Skip jika risiko SL > 3% ekuitas),
#    Circuit Breaker (2 SL = Half-Size, 3 SL / Daily -4% = Jeda 8 Jam),
#    Cooldown SL 8 Jam, & Post-TP EMA7 Pullback Reset.
# 4. EKSEKUSI & EXIT WR > 50%: Top-of-Book PostOnly (bid1/ask1 + 1x retry),
#    SL 1.3x ATR15M (0.8%-1.8%), TP1 1.65R, & Profit Lock MFE 2-Tahap.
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
# KONFIGURASI UTAMA
# ==============================================================================
BYBIT_BASE = os.getenv("BYBIT_API_BASE", "https://api.bybit.com").rstrip("/")
RELAY_SECRET = os.getenv("RELAY_SECRET", "").strip()
API_KEY = os.getenv("BYBIT_API_KEY", "").strip()
API_SECRET = os.getenv("BYBIT_API_SECRET", "").strip()
SHEETS_WEBHOOK = os.getenv("GOOGLE_SHEETS_WEBHOOK_URL", "").strip()
LIVE_EXECUTION = os.getenv("ENABLE_LIVE_EXECUTION", "false").lower() == "true"

INITIAL_CAPITAL_USDT = float(os.getenv("INITIAL_CAPITAL_USDT", "13.7"))
MAX_CONCURRENT_POSITIONS = 2
MIN_ORDER_VALUE_USDT = 6.0
MAX_SAFE_LEVERAGE = 10
MAX_RISK_PER_TRADE_PCT = 0.03      # Skip koin jika min-order SL > 3% ekuitas
DAILY_LOSS_LIMIT_PCT = -0.04       # Rugi harian <= -4% -> Circuit Breaker 8 jam
COOLING_OFF_SL_HOURS = 4.0         # Jeda 4 jam jika 3 SL berturut-turut (1 candle 4H)
COOLING_OFF_DAILY_HOURS = 8.0      # Jeda 8 jam jika rugi harian <= -4% (1 sesi penuh)
SL_COOLDOWN_HOURS = 8.0
MIN_SCORE_ENTRY = 75.0
EXCELLENT_SCORE = 88.0
SCREENER_TOP_N = 10
KETINGGALAN_KERETA_PCT = 0.006    # Batal order antre jika harga lari >= 0.60%

# ==============================================================================
# UTILITAS WAKTU & API BYBIT V5
# ==============================================================================
def now_wita_str():
    tz_wita = timezone(timedelta(hours=8))
    return datetime.now(tz_wita).strftime("%Y-%m-%d %H:%M:%S WITA")

def today_wita_str(ts_ms=None):
    tz_wita = timezone(timedelta(hours=8))
    dt = datetime.fromtimestamp(ts_ms / 1000.0, tz=tz_wita) if ts_ms else datetime.now(tz_wita)
    return dt.strftime("%Y-%m-%d")

def _build_headers(extra=None):
    h = {"Accept": "application/json", "User-Agent": "ApexQuantV3/1.0"}
    if RELAY_SECRET:
        h["x-relay-secret"] = RELAY_SECRET
    if extra:
        h.update(extra)
    return h

def bybit_public_get(path, params=None):
    qs = urllib.parse.urlencode(params or {})
    url = f"{BYBIT_BASE}{path}" + (f"?{qs}" if qs else "")
    req = urllib.request.Request(url, headers=_build_headers(), method="GET")
    try:
        with urllib.request.urlopen(req, timeout=12) as resp:
            data = json.loads(resp.read().decode())
            if data.get("retCode") == 0:
                return data.get("result", {})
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
        body = None
        extra_h = {}
    else:
        payload = json.dumps(params, separators=(",", ":"))
        url = f"{BYBIT_BASE}{path}"
        body = payload.encode("utf-8")
        extra_h = {"Content-Type": "application/json"}

    sign_str = ts + API_KEY + recv + payload
    sig = hmac.new(API_SECRET.encode("utf-8"), sign_str.encode("utf-8"), hashlib.sha256).hexdigest()

    headers = _build_headers({
        "X-BAPI-API-KEY": API_KEY,
        "X-BAPI-TIMESTAMP": ts,
        "X-BAPI-SIGN": sig,
        "X-BAPI-RECV-WINDOW": recv,
        "X-BAPI-SIGN-TYPE": "2",
        **extra_h,
    })
    req = urllib.request.Request(url, data=body, headers=headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=12) as resp:
            j = json.loads(resp.read().decode())
            rc = j.get("retCode", -1)
            return {"ok": rc == 0, "retCode": rc, "retMsg": j.get("retMsg", ""), "result": j.get("result", {})}
    except Exception as e:
        return {"ok": False, "retCode": -1, "retMsg": str(e), "result": {}}

def round_step(value, step):
    if step <= 0:
        return str(value)
    dec = max(0, int(round(-math.log10(step))))
    val = math.floor(value / step + 1e-9) * step
    return f"{val:.{dec}f}"

# ==============================================================================
# INDIKATOR KUANTITATIF (EMA SEJATI, WILDER RMA, CHOP14, ER10, RS vs BTC)
# ==============================================================================
def ema_series(values, period):
    n = len(values)
    if n < period:
        return [None] * n
    k = 2.0 / (period + 1.0)
    out = [None] * (period - 1)
    ema = sum(values[:period]) / float(period)
    out.append(ema)
    for v in values[period:]:
        ema = v * k + ema * (1.0 - k)
        out.append(ema)
    return out

def wilder_rma(values, period):
    n = len(values)
    if n < period:
        return [None] * n
    out = [None] * (period - 1)
    rma = sum(values[:period]) / float(period)
    out.append(rma)
    for v in values[period:]:
        rma = ((rma * (period - 1)) + v) / float(period)
        out.append(rma)
    return out

def calc_atr_series(h, l, c, period=14):
    tr = [h[0] - l[0]]
    for i in range(1, len(c)):
        tr.append(max(h[i] - l[i], abs(h[i] - c[i - 1]), abs(l[i] - c[i - 1])))
    return wilder_rma(tr, period)

def calc_rsi(c, period=14):
    if len(c) <= period:
        return 50.0
    gains, losses = [], []
    for i in range(1, len(c)):
        d = c[i] - c[i - 1]
        gains.append(max(d, 0.0))
        losses.append(max(-d, 0.0))
    ag = wilder_rma(gains, period)[-1]
    al = wilder_rma(losses, period)[-1]
    if ag is None or al is None:
        return 50.0
    if al <= 1e-12:
        return 100.0 if ag > 0 else 50.0
    return 100.0 - (100.0 / (1.0 + ag / al))

def calc_adx_di(h, l, c, period=14):
    if len(c) < period * 2 + 2:
        return 0.0, 0.0, 0.0
    tr_s, pdm_s, mdm_s = [], [], []
    for i in range(1, len(c)):
        up = h[i] - h[i - 1]
        dn = l[i - 1] - l[i]
        pdm_s.append(up if (up > dn and up > 0) else 0.0)
        mdm_s.append(dn if (dn > up and dn > 0) else 0.0)
        tr_s.append(max(h[i] - l[i], abs(h[i] - c[i - 1]), abs(l[i] - c[i - 1])))
    sm_tr = wilder_rma(tr_s, period)
    sm_p = wilder_rma(pdm_s, period)
    sm_m = wilder_rma(mdm_s, period)
    dx_vals, last_pdi, last_mdi = [], 0.0, 0.0
    for tv, pv, mv in zip(sm_tr, sm_p, sm_m):
        if tv is None or tv <= 1e-12:
            continue
        pdi = 100.0 * pv / tv
        mdi = 100.0 * mv / tv
        den = pdi + mdi
        dx_vals.append(100.0 * abs(pdi - mdi) / den if den > 1e-12 else 0.0)
        last_pdi, last_mdi = pdi, mdi
    adx_s = wilder_rma(dx_vals, period)
    adx = adx_s[-1] if (adx_s and adx_s[-1] is not None) else 0.0
    return round(adx, 2), round(last_pdi, 2), round(last_mdi, 2)

def calc_chop(h, l, c, period=14):
    if len(c) < period + 1:
        return 50.0
    tr_sum = 0.0
    for i in range(len(c) - period, len(c)):
        tr_sum += max(h[i] - l[i], abs(h[i] - c[i - 1]), abs(l[i] - c[i - 1]))
    rng = max(h[-period:]) - min(l[-period:])
    if rng <= 1e-12 or tr_sum <= 0:
        return 100.0
    return round(100.0 * math.log10(tr_sum / rng) / math.log10(period), 2)

def calc_er(c, period=10):
    if len(c) <= period:
        return 0.0
    direction = abs(c[-1] - c[-(period + 1)])
    vol = sum(abs(c[i] - c[i - 1]) for i in range(len(c) - period, len(c)))
    return round(direction / vol, 4) if vol > 1e-12 else 0.0

def calc_rs_vs_btc(c_alt, c_btc):
    n = min(len(c_alt), len(c_btc))
    if n < 25:
        return {"above_ema20": False, "roc20": 0.0}
    rs = [c_alt[-n + i] / max(1e-12, c_btc[-n + i]) for i in range(n)]
    ema20 = ema_series(rs, 20)[-1] or rs[-1]
    roc20 = (rs[-1] - rs[-21]) / rs[-21] if rs[-21] > 0 else 0.0
    return {"above_ema20": rs[-1] > ema20, "roc20": round(roc20, 5)}

def calc_zscore(values, period=20):
    if len(values) < period:
        return 0.0
    win = values[-period:]
    mean = sum(win) / float(period)
    var = sum((x - mean) ** 2 for x in win) / float(period)
    std = math.sqrt(var)
    if std <= 1e-12:
        return 0.0
    return round((values[-1] - mean) / std, 3)

def calc_ver(h, l, c, short_p=5, long_p=20):
    if len(c) < long_p + 2:
        return 1.0
    atr_s = calc_atr_series(h, l, c, short_p)[-1]
    atr_l = calc_atr_series(h, l, c, long_p)[-1]
    if not atr_s or not atr_l or atr_l <= 1e-12:
        return 1.0
    return round(atr_s / atr_l, 3)

def calc_donchian_breakout(h, l, c, period=20):
    if len(c) < period + 2:
        return None
    prev_high = max(h[-(period + 1):-1])
    prev_low = min(l[-(period + 1):-1])
    if c[-1] > prev_high:
        return "LONG"
    if c[-1] < prev_low:
        return "SHORT"
    return None

# ==============================================================================
# PENGAMBILAN DATA BYBIT V5
# ==============================================================================
def fetch_klines(symbol, interval, limit=120):
    res = bybit_public_get("/v5/market/kline", {"category": "linear", "symbol": symbol, "interval": str(interval), "limit": limit})
    raw = res.get("list", [])
    if len(raw) < 35:
        return None
    raw = list(reversed(raw))  # Urutkan dari terlama -> terbaru
    return {
        "t": [int(x[0]) for x in raw],
        "o": [float(x[1]) for x in raw],
        "h": [float(x[2]) for x in raw],
        "l": [float(x[3]) for x in raw],
        "c": [float(x[4]) for x in raw],
        "v": [float(x[5]) for x in raw],
    }

def fetch_instruments_map():
    res = bybit_public_get("/v5/market/instruments-info", {"category": "linear", "limit": 1000})
    out = {}
    for it in res.get("list", []):
        if it.get("status") != "Trading" or it.get("quoteCoin") != "USDT":
            continue
        sym = it.get("symbol", "")
        pf = it.get("priceFilter", {})
        lf = it.get("lotSizeFilter", {})
        lv = it.get("leverageFilter", {})
        out[sym] = {
            "tickSize": float(pf.get("tickSize", 0.01)),
            "qtyStep": float(lf.get("qtyStep", 0.01)),
            "minOrderQty": float(lf.get("minOrderQty", 0.01)),
            "maxLeverage": float(lv.get("maxLeverage", 20)),
        }
    return out

def fetch_spot_symbols():
    res = bybit_public_get("/v5/market/instruments-info", {"category": "spot", "limit": 1000})
    return {
        it.get("symbol", "")
        for it in res.get("list", [])
        if it.get("status") == "Trading" and it.get("quoteCoin") == "USDT"
    }

def is_crypto_spot_backed(sym, spot_set):
    if not spot_set:
        return True
    return (sym in spot_set) or (sym.startswith("1000") and sym[4:] in spot_set)

def fetch_tickers_map():
    res = bybit_public_get("/v5/market/tickers", {"category": "linear"})
    out = {}
    for t in res.get("list", []):
        sym = t.get("symbol", "")
        if not sym.endswith("USDT"):
            continue
        last = float(t.get("lastPrice") or 0)
        bid = float(t.get("bid1Price") or last or 0)
        ask = float(t.get("ask1Price") or last or 0)
        spread = (ask - bid) / bid if bid > 0 else 1.0
        out[sym] = {
            "symbol": sym,
            "lastPrice": last,
            "bid": bid,
            "ask": ask,
            "spreadPct": max(0.0, spread),
            "turnover24h": float(t.get("turnover24h") or 0),
            "price24hPcnt": float(t.get("price24hPcnt") or 0) * 100.0,
        }
    return out

def get_fresh_tob(symbol, fallback_last, fallback_bid=0.0, fallback_ask=0.0):
    res = bybit_public_get("/v5/market/tickers", {"category": "linear", "symbol": symbol})
    lst = res.get("list", [])
    if lst:
        row = lst[0]
        last = float(row.get("lastPrice") or fallback_last or 0)
        bid = float(row.get("bid1Price") or last or fallback_bid or 0)
        ask = float(row.get("ask1Price") or last or fallback_ask or 0)
        if last > 0:
            return {
                "last": last,
                "bid": bid if bid > 0 else last,
                "ask": ask if ask > 0 else last,
            }
    last = fallback_last or 0.0
    return {
        "last": last,
        "bid": fallback_bid if fallback_bid > 0 else last,
        "ask": fallback_ask if fallback_ask > 0 else last,
    }

# ==============================================================================
# AKUN, PERFORMA, CIRCUIT BREAKER & MANAJEMEN POSISI
# ==============================================================================
def get_wallet(fallback=INITIAL_CAPITAL_USDT):
    r = bybit_signed_req("GET", "/v5/account/wallet-balance", {"accountType": "UNIFIED", "coin": "USDT"})
    if not r["ok"] or not r["result"].get("list"):
        return {"equity": fallback, "available": fallback}
    acct = r["result"]["list"][0]
    usdt = next((c for c in acct.get("coin", []) if c.get("coin") == "USDT"), {})
    eq = float(usdt.get("equity") or usdt.get("walletBalance") or fallback)
    av = float(acct.get("totalAvailableBalance") or eq)
    return {"equity": eq if eq > 0 else fallback, "available": max(0.0, av)}

def classify_coin_tier(symbol, stat, released_kandang):
    wins = stat["wins"] if stat else 0
    losses = stat["losses"] if stat else 0
    wr = stat["winRatePct"] if stat else 0.0
    net_pnl = stat["netPnlUsdt"] if stat else 0.0
    net_win, net_loss = wins - losses, losses - wins

    if symbol in released_kandang:
        if net_loss >= 2:
            return "EX_KANDANG"
        if net_loss == 1:
            return "PRE_KANDANG"
    if net_win >= 3 and wr >= 70.0 and net_pnl > 0:
        return "VIP"
    if net_win >= 2 and wr >= 60.0 and net_pnl > 0:
        return "PRE_VIP"
    if wins == 0 and losses == 1:
        return "PRE_KANDANG"
    return "NORMAL"

def get_tier_badge(tier):
    return {"VIP": "👑 VIP", "PRE_VIP": "⭐ Pre-VIP", "PRE_KANDANG": "⚠️ Pre-Kandang", "EX_KANDANG": "🔓 Ex-Kandang"}.get(tier, "Normal")

def get_engine_label(r):
    reason = str(r.get("reason", ""))
    if "[M2A:" in reason:
        return "Mesin 2A (ETI)"
    if "[M2B:" in reason:
        return "Mesin 2B (Band-Walk)"
    if "[M2C:" in reason:
        return "Mesin 2C (Range)"
    if r.get("status") in ("CHOPPY", "NO_TREND", "OVEREXTENDED"):
        return "Mesin 1 (M2: Skip)"
    return "Mesin 1"
    
def get_engine_code(sig):
    reason = str(sig.get("reason", ""))
    if "[M2A:" in reason: return "M2A"
    if "[M2B:" in reason: return "M2B"
    if "[M2C:" in reason: return "M2C"
    return "M1"

def get_priority_rank(tier, score):
    if tier == "VIP" and score >= MIN_SCORE_ENTRY: return 1
    if tier == "PRE_VIP" and score >= EXCELLENT_SCORE: return 2
    if tier == "NORMAL" and score >= EXCELLENT_SCORE: return 3
    if tier == "PRE_VIP" and score >= MIN_SCORE_ENTRY: return 4
    if tier == "NORMAL" and score >= MIN_SCORE_ENTRY: return 5
    if tier == "PRE_KANDANG" and score >= EXCELLENT_SCORE: return 6
    if tier == "EX_KANDANG" and score >= EXCELLENT_SCORE: return 7
    return 8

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

def fetch_kandang_from_sheets():
    active_kandang, released_kandang = {}, set()
    if not SHEETS_WEBHOOK:
        return active_kandang, released_kandang
    try:
        req = urllib.request.Request(SHEETS_WEBHOOK, method="GET")
        with urllib.request.urlopen(req, timeout=12) as resp:
            j = json.loads(resp.read().decode())
            if j.get("ok"):
                for it in j.get("activeKandang", []):
                    active_kandang[it["symbol"]] = {"level": it["level"], "sisaHari": it["sisaHari"]}
                for sym in j.get("releasedKandang", []):
                    released_kandang.add(sym)
    except Exception as e:
        print(f"⚠️ Gagal baca Kandang_Koin: {e}")
    return active_kandang, released_kandang

def is_breakeven_trade(pnl, entry_price, qty):
    notional = entry_price * qty
    if notional > 0:
        net_pct = pnl / notional
        return -0.0030 <= net_pct <= 0.0035
    return abs(pnl) <= 0.03

def get_performance_and_cb(equity):
    r = bybit_signed_req("GET", "/v5/position/closed-pnl", {"category": "linear", "limit": 50})
    lst = r["result"].get("list", []) if r["ok"] else []
    
    # Ambil histori order untuk mencocokkan label mesin (M1, M2A, M2B, M2C) dari orderLinkId
    r_ord = bybit_signed_req("GET", "/v5/order/history", {"category": "linear", "orderStatus": "Filled", "limit": 50})
    ord_list = r_ord["result"].get("list", []) if r_ord["ok"] else []
    engine_entries = []
    for o in ord_list:
        lid = str(o.get("orderLinkId") or "")
        pref = lid.split("_")[0] if "_" in lid else ""
        if pref in ("M1", "M2A", "M2B", "M2C"):
            engine_entries.append({
                "symbol": o.get("symbol", ""),
                "dir": "LONG" if o.get("side") == "Buy" else "SHORT",
                "ts": int(o.get("createdTime") or 0),
                "engine": pref,
            })

    def _find_trade_engine(sym_t, dir_t, close_ts):
        for e in engine_entries:
            if e["symbol"] == sym_t and e["dir"] == dir_t and e["ts"] <= close_ts:
                return e["engine"]
        return "-"
    
    now_ms = int(time.time() * 1000)
    today_str = today_wita_str()

    consec_losses = 0
    for it in lst:
        pnl_c = float(it.get("closedPnl") or 0)
        ep_c = float(it.get("avgEntryPrice") or 0)
        qty_c = float(it.get("closedSize") or it.get("qty") or 0)
        if is_breakeven_trade(pnl_c, ep_c, qty_c):
            continue  # BE (scratch) netral: tidak menambah SL, tidak me-reset streak
        if pnl_c < 0:
            consec_losses += 1
        else:
            break

    today_pnl, last_loss_ts = 0.0, 0
    wins, losses, sum_w, sum_l = 0, 0, 0.0, 0.0
    sl_cooldowns = {}
    last_trade_by_coin = {}
    coin_map = {}
    recent_trades = []

    for it in lst:
        sym = it.get("symbol", "")
        pnl = float(it.get("closedPnl") or 0)
        ts = int(it.get("updatedTime") or it.get("createdTime") or 0)
        side_dir = "LONG" if it.get("side") == "Sell" else "SHORT"
        ep = float(it.get("avgEntryPrice") or 0)
        qty_tr = float(it.get("closedSize") or it.get("qty") or 0)
        is_be = is_breakeven_trade(pnl, ep, qty_tr)
        status_tr = "BE" if is_be else ("TP" if pnl > 0 else "SL")

        if status_tr == "TP":
            wins += 1
            sum_w += pnl
        elif status_tr == "SL":
            losses += 1
            sum_l += pnl
            if last_loss_ts == 0:
                last_loss_ts = ts

        if ts > 0 and today_wita_str(ts) == today_str:
            today_pnl += pnl

        if sym and sym not in last_trade_by_coin:
            last_trade_by_coin[sym] = {"status": status_tr, "side": side_dir, "ts": ts, "pnl": pnl}
            if status_tr == "SL" and (now_ms - ts) < SL_COOLDOWN_HOURS * 3_600_000:
                sl_cooldowns[sym] = (SL_COOLDOWN_HOURS * 3_600_000 - (now_ms - ts)) / 3_600_000

        tid = str(it.get("orderId") or f"{sym}_{ts}_{pnl:.4f}")
        recent_trades.append({
            "tradeId": tid, "timestampMs": ts, "symbol": sym, "side": side_dir,
            "status": status_tr,
            "engine": _find_trade_engine(sym, side_dir, ts),
            "entryPrice": ep,
            "exitPrice": float(it.get("avgExitPrice") or 0),
            "qty": qty_tr,
            "closedPnl": pnl,
        })
        cm = coin_map.setdefault(sym, {"wins": 0, "losses": 0, "netPnlUsdt": 0.0})
        cm["netPnlUsdt"] += pnl
        if status_tr == "TP":
            cm["wins"] += 1
        elif status_tr == "SL":
            cm["losses"] += 1

    daily_pct = today_pnl / equity if equity > 0 else 0.0
    daily_trig = daily_pct <= DAILY_LOSS_LIMIT_PCT
    sl_trig = consec_losses >= 3
    cb_trig = daily_trig or sl_trig
    cool_hours = COOLING_OFF_DAILY_HOURS if daily_trig else COOLING_OFF_SL_HOURS
    cool_ms = cool_hours * 3_600_000
    elapsed = (now_ms - last_loss_ts) if last_loss_ts > 0 else cool_ms
    cooling_active = cb_trig and (elapsed < cool_ms)
    cooling_left = (cool_ms - elapsed) / 3_600_000 if cooling_active else 0.0

    total = wins + losses
    return {
        "wins": wins,
        "losses": losses,
        "wr": (wins / total * 100.0) if total > 0 else 0.0,
        "avgWin": sum_w / wins if wins > 0 else 0.0,
        "avgLoss": sum_l / losses if losses > 0 else 0.0,
        "todayPnl": today_pnl,
        "consecLosses": consec_losses,
        "halfSize": consec_losses == 2,
        "coolingActive": cooling_active,
        "coolingHoursLeft": cooling_left,
        "slCooldowns": sl_cooldowns,
        "lastTradeByCoin": last_trade_by_coin,
        "surplusUsdt": equity - INITIAL_CAPITAL_USDT,
        "byCoin": [
            {
                "symbol": s, "wins": d["wins"], "losses": d["losses"],
                "winRatePct": (d["wins"] / (d["wins"] + d["losses"]) * 100.0) if (d["wins"] + d["losses"]) else 0.0,
                "netPnlUsdt": d["netPnlUsdt"],
            }
            for s, d in coin_map.items()
        ],
        "recentTrades": list(reversed(recent_trades)),
    }

def get_open_positions():
    r = bybit_signed_req("GET", "/v5/position/list", {"category": "linear", "settleCoin": "USDT"})
    if not r["ok"]:
        return []
    out = []
    for p in r["result"].get("list", []):
        sz = float(p.get("size") or 0)
        if sz > 0 and p.get("side") != "None":
            out.append({
                "symbol": p["symbol"],
                "side": p["side"],
                "size": sz,
                "avgPrice": float(p.get("avgPrice") or 0),
                "markPrice": float(p.get("markPrice") or 0),
                "unrealisedPnl": float(p.get("unrealisedPnl") or 0),
                "stopLoss": float(p.get("stopLoss") or 0),
                "takeProfit": float(p.get("takeProfit") or 0),
                "createdTime": int(p.get("createdTime") or 0),
            })
    return out

def get_open_orders():
    r = bybit_signed_req("GET", "/v5/order/realtime", {"category": "linear", "settleCoin": "USDT"})
    if not r["ok"]:
        return []
    return [
        {
            "orderId": str(o["orderId"]),
            "symbol": o["symbol"],
            "side": o["side"],
            "price": float(o.get("price") or 0),
            "reduceOnly": bool(o.get("reduceOnly")),
            "createdTime": int(o.get("createdTime") or 0),
        }
        for o in r["result"].get("list", [])
    ]

def cancel_order(symbol, order_id):
    if not LIVE_EXECUTION:
        return True
    r = bybit_signed_req("POST", "/v5/order/cancel", {"category": "linear", "symbol": symbol, "orderId": order_id})
    return r["ok"]

def get_peak_since_entry(symbol, is_long, created_ms, mark_price):
    if created_ms <= 0:
        return mark_price
    k = fetch_klines(symbol, 5, 120)
    if not k:
        return mark_price
    peak = mark_price
    for i in range(len(k["t"])):
        if k["t"][i] < created_ms:
            continue
        if is_long and k["h"][i] > peak:
            peak = k["h"][i]
        if (not is_long) and k["l"][i] > 0 and k["l"][i] < peak:
            peak = k["l"][i]
    return peak

def manage_positions_mfe(positions, instruments):
    logs = []
    has_action = False
    for pos in positions:
        sym = pos["symbol"]
        is_long = pos["side"] == "Buy"
        avg, mark, sl, tp = pos["avgPrice"], pos["markPrice"], pos["stopLoss"], pos["takeProfit"]
        if avg <= 0 or mark <= 0:
            continue
        pnl_pct = ((mark - avg) / avg * 100.0) if is_long else ((avg - mark) / avg * 100.0)
        logs.append(f"📌 [POSISI] {sym} {pos['side']} | PnL: {pnl_pct:+.2f}% (${pos['unrealisedPnl']:.2f}) | SL: {sl} | TP1: {tp}")

        if sl <= 0 or tp <= 0:
            continue

        # --- QUANT ADVERSE MICRO-STRUCTURE EXIT (100% Kuantitatif, Nol Waktu) ---
        # Hanya aktif jika: (1) Profit Lock belum kena, (2) Posisi sedang tertekan (PnL <= -0.25%),
        # (3) 2 closed candle 5m patah EMA14 5m + EMA7/14 silang + RSI 5m rusak + candle terakhir searah rugi.
        sl_in_loss = (sl < avg) if is_long else (sl > avg)
        if sl_in_loss and pnl_pct <= -0.25:
            k5_pos = fetch_klines(sym, 5, 45)
            if k5_pos:
                o5_p, c5_p = k5_pos["o"][:-1], k5_pos["c"][:-1]
                ema7_5p = ema_series(c5_p, 7)
                ema14_5p = ema_series(c5_p, 14)
                rsi_5p = calc_rsi(c5_p, 14)

                if (
                    len(ema14_5p) >= 2
                    and ema7_5p[-1] is not None
                    and ema14_5p[-1] is not None
                    and ema14_5p[-2] is not None
                ):
                    if is_long:
                        broken_5m = (c5_p[-1] < ema14_5p[-1]) and (c5_p[-2] < ema14_5p[-2]) and (ema7_5p[-1] < ema14_5p[-1])
                        mom_dead = (rsi_5p < 42.0) and (c5_p[-1] < o5_p[-1])
                    else:
                        broken_5m = (c5_p[-1] > ema14_5p[-1]) and (c5_p[-2] > ema14_5p[-2]) and (ema7_5p[-1] > ema14_5p[-1])
                        mom_dead = (rsi_5p > 58.0) and (c5_p[-1] > o5_p[-1])

                    if broken_5m and mom_dead:
                        tick_p = instruments.get(sym, {}).get("tickSize", 0.01)
                        be_price = avg * (1.0015 if is_long else 0.9985)
                        be_str = round_step(be_price, tick_p)
                        alasan_q = f"5m-Break PnL:{pnl_pct:.2f}% RSI5:{rsi_5p:.0f}"

                        need_tp_be = (tp > be_price * 1.0005) if is_long else (tp < be_price * 0.9995)
                        if need_tp_be:
                            if not LIVE_EXECUTION:
                                logs.append(f"🧪 [DRY-RUN QUANT TP->BE] {sym} ({alasan_q}) | TP -> {be_str}")
                                has_action = True
                                continue
                            r_ts = bybit_signed_req("POST", "/v5/position/trading-stop", {
                                "category": "linear", "symbol": sym, "takeProfit": be_str, "tpslMode": "Full", "positionIdx": 0
                            })
                            if r_ts["ok"]:
                                logs.append(f"🛡️ [QUANT EXIT TP->BE] {sym} ({alasan_q}) | TP -> {be_str}")
                                has_action = True
                                continue

        peak = get_peak_since_entry(sym, is_long, pos["createdTime"], mark)
        profit_dist = (peak - avg) if is_long else (avg - peak)
        if profit_dist <= 0:
            continue

        tp_dist = abs(tp - avg)
        sl_in_loss = (sl < avg) if is_long else (sl > avg)
        init_risk = abs(avg - sl) if sl_in_loss else (tp_dist / 1.65)

        target_sl, label = None, ""
        # Profit Lock 1-Tahap (BE+): MFE >= 0.85R -> Lock +0.15R (min +0.15% tutup fee), lalu biarkan lari ke Full TP
        if sl_in_loss and profit_dist >= init_risk * 0.85:
            lock_d = max(init_risk * 0.15, avg * 0.0015)
            target_sl = (avg + lock_d) if is_long else (avg - lock_d)
            label = "BE+ Lock (+0.15R)"

        if target_sl is None:
            continue
        better = (target_sl > sl and target_sl < mark) if is_long else (target_sl < sl and target_sl > mark)
        if not better:
            continue

        tick = instruments.get(sym, {}).get("tickSize", 0.01)
        new_sl_str = round_step(target_sl, tick)
        if not LIVE_EXECUTION:
            logs.append(f"🧪 [DRY-RUN PROFIT LOCK] {sym} {label} | SL: {sl} -> {new_sl_str}")
            has_action = True
            continue
        r = bybit_signed_req("POST", "/v5/position/trading-stop", {
            "category": "linear", "symbol": sym, "stopLoss": new_sl_str, "tpslMode": "Full", "positionIdx": 0
        })
        if r["ok"]:
            logs.append(f"🛡️ [PROFIT LOCK] {sym} {label} | SL: {sl} -> {new_sl_str}")
            has_action = True
        else:
            logs.append(f"⚠️ [GAGAL LOCK SL] {sym}: {r['retMsg']}")
    return logs, has_action

# ==============================================================================
# MESIN ANALISA APEX QUANT FUTURES V3 (LAPISAN 1 & LAPISAN 2)
# ==============================================================================
def has_post_tp_ema7_pullback(k15, tp_ts_ms, direction):
    c = k15["c"]
    ema7 = ema_series(c, 7)
    for i in range(len(c)):
        if ema7[i] is None:
            continue
        if k15["t"][i] > tp_ts_ms:
            if direction == "LONG" and k15["l"][i] <= ema7[i]:
                return True
            if direction == "SHORT" and k15["h"][i] >= ema7[i]:
                return True
    return False

def analyze_engine2_impulse(symbol, ticker, k1h, k15, btc_1h_c, btc_15m, adx_1h, er_1h, chop_1h, quant_power, last_trade=None):
    """
    MESIN 2 TRIPLE-MODE (All-Weather Complement untuk Mesin 1):
    - Mode 2A (ETI): Awal tren / reversal 15m saat 4H/1H lagging atau ADX baru naik.
    - Mode 2B (Band-Walk): Lanjutan tren kuat panjang & koreksi dangkal EMA7 (over-bull/over-bear) dengan pagar anti-pucuk.
    - Mode 2C (Mean-Reversion): Pantulan ekstrem BB/Z-Score saat pasar 1H sideways (ADX < 22).
    """
    o15, h15, l15, c15, v15 = k15["o"][:-1], k15["h"][:-1], k15["l"][:-1], k15["c"][:-1], k15["v"][:-1]
    c1 = k1h["c"][:-1]
    price = ticker["lastPrice"]

    if len(c15) < 35:
        return None

    atr_15 = calc_atr_series(h15, l15, c15, 14)[-1] or (price * 0.005)
    rsi_15 = calc_rsi(c15, 14)
    adx_15, _, _ = calc_adx_di(h15, l15, c15, 14)
    er_15 = calc_er(c15, 10)
    ver = calc_ver(h15, l15, c15, 5, 20)
    z_now = calc_zscore(c15, 20)
    avg_vol = sum(v15[-21:-1]) / 20.0 if len(v15) >= 21 else max(1e-9, v15[-1])
    rel_vol = v15[-1] / max(1e-9, avg_vol)
    rs = calc_rs_vs_btc(c1, btc_1h_c)
    rng = max(h15[-1] - l15[-1], c15[-1] * 0.0001)
    body_purity = abs(c15[-1] - o15[-1]) / rng

    ema7 = ema_series(c15, 7)
    ema14 = ema_series(c15, 14)
    ema28 = ema_series(c15, 28)

    def _is_dup_reentry(direction):
        if last_trade and last_trade["status"] in ("TP", "BE") and last_trade["side"] == direction:
            if (time.time() * 1000 - last_trade["ts"]) < 6 * 3_600_000:
                if k15["t"][-2] <= last_trade["ts"]:
                    return True
        return False

    def _btc_headwind(direction):
        if btc_15m and len(btc_15m["c"]) >= 35:
            bh, bl, bc = btc_15m["h"][:-1], btc_15m["l"][:-1], btc_15m["c"][:-1]
            btc_ema7 = ema_series(bc, 7)[-1]
            btc_ema14 = ema_series(bc, 14)[-1]
            btc_adx15, _, _ = calc_adx_di(bh, bl, bc, 14)
            btc_bull = (bc[-1] > btc_ema14) and (btc_ema7 >= btc_ema14)
            btc_bear = (bc[-1] < btc_ema14) and (btc_ema7 <= btc_ema14)
            headwind = (btc_adx15 >= 22.0) and ((direction == "LONG" and btc_bear) or (direction == "SHORT" and btc_bull))
            rs_ext_ok = (rs["roc20"] >= 0.025) if direction == "LONG" else (rs["roc20"] <= -0.025)
            return headwind and not rs_ext_ok
        return False

    # ==========================================================================
    # MODE 2A: EARLY TREND IGNITION (ETI) — Awal Tren / Reversal / Lagging ADX
    # ==========================================================================
    if not any(x is None for x in (ema7[-1], ema14[-1], ema28[-1], ema7[-4], ema14[-4], ema28[-4])):
        bull_now = ema7[-1] > ema14[-1] > ema28[-1]
        bear_now = ema7[-1] < ema14[-1] < ema28[-1]
        fresh_bull = bull_now and not (ema7[-4] > ema14[-4] > ema28[-4])
        fresh_bear = bear_now and not (ema7[-4] < ema14[-4] < ema28[-4])
        eti_dir = "LONG" if fresh_bull else ("SHORT" if fresh_bear else None)

        if eti_dir and not _is_dup_reentry(eti_dir):
            micro_break = (c15[-1] > max(h15[-5:-1])) if eti_dir == "LONG" else (c15[-1] < min(l15[-5:-1]))
            rsi_ok = (52.0 <= rsi_15 <= 68.0) if eti_dir == "LONG" else (32.0 <= rsi_15 <= 48.0)
            candle_ok = (c15[-1] > o15[-1]) if eti_dir == "LONG" else (c15[-1] < o15[-1])
            dist_ema14 = abs(price - ema14[-1]) / max(atr_15, 1e-12)

            if micro_break and rsi_ok and candle_ok and body_purity >= 0.58 and rel_vol >= 1.20 and dist_ema14 <= 1.35 and ver >= 1.05:
                if not _btc_headwind(eti_dir):
                    sl_pct = max(0.008, min(0.016, (atr_15 * 1.15) / price))
                    sl_price = price * (1.0 - sl_pct) if eti_dir == "LONG" else price * (1.0 + sl_pct)
                    tp1_price = price * (1.0 + sl_pct * 1.65) if eti_dir == "LONG" else price * (1.0 - sl_pct * 1.65)

                    score = 80.0
                    if ver >= 1.25: score += 5.0
                    if rel_vol >= 1.60: score += 5.0
                    if er_1h >= 0.40 or abs(rs["roc20"]) >= 0.015: score += 5.0

                    return {
                        "symbol": symbol, "direction": eti_dir, "status": "ENTRY_READY",
                        "engine": "M2_IMPULSE", "score": round(score, 1), "quant": quant_power,
                        "entry": price, "bid": ticker.get("bid", price), "ask": ticker.get("ask", price),
                        "sl": sl_price, "tp1": tp1_price, "slPct": sl_pct,
                        "reason": f"[M2A:ETI] EMAFlip Dist:{dist_ema14:.2f}xATR RSI:{rsi_15:.0f} VER:{ver:.2f} Vol:{rel_vol:.1f}x",
                    }

        # ======================================================================
        # MODE 2B: BAND-WALK CONTINUATION — Tren Kuat Panjang & Koreksi Dangkal EMA7
        # ======================================================================
        bw_dir = "LONG" if bull_now else ("SHORT" if bear_now else None)
        if bw_dir and adx_15 >= 24.0 and er_15 >= 0.35 and ver >= 1.05 and not _is_dup_reentry(bw_dir):
            dist_ema7 = abs(price - ema7[-1]) / max(atr_15, 1e-12)
            # Nafas masih panjang: Z-Score kuat (1.0-2.35) & RSI belum klimaks (maks 80 / min 20)
            z_ok = (1.0 <= z_now <= 2.35) if bw_dir == "LONG" else (-2.35 <= z_now <= -1.0)
            rsi_bw = (58.0 <= rsi_15 <= 80.0) if bw_dir == "LONG" else (20.0 <= rsi_15 <= 42.0)
            candle_ok = (c15[-1] > o15[-1]) if bw_dir == "LONG" else (c15[-1] < o15[-1])
            # Koreksi dangkal menyentuh/dekat EMA7 ATAU dorongan body kuat searah tren
            near_ema7 = (l15[-1] <= ema7[-1] + atr_15 * 0.25) if bw_dir == "LONG" else (h15[-1] >= ema7[-1] - atr_15 * 0.25)
            strong_push = body_purity >= 0.62 and rel_vol >= 1.25

            if z_ok and rsi_bw and candle_ok and dist_ema7 <= 0.85 and rel_vol >= 1.00 and (near_ema7 or strong_push):
                if not _btc_headwind(bw_dir):
                    sl_pct = max(0.008, min(0.016, (atr_15 * 1.15) / price))
                    sl_price = price * (1.0 - sl_pct) if bw_dir == "LONG" else price * (1.0 + sl_pct)
                    tp1_price = price * (1.0 + sl_pct * 1.65) if bw_dir == "LONG" else price * (1.0 - sl_pct * 1.65)

                    score = 81.0
                    if adx_15 >= 32.0: score += 5.0
                    if rel_vol >= 1.50: score += 5.0
                    if abs(rs["roc20"]) >= 0.015: score += 4.0

                    return {
                        "symbol": symbol, "direction": bw_dir, "status": "ENTRY_READY",
                        "engine": "M2_IMPULSE", "score": round(score, 1), "quant": quant_power,
                        "entry": price, "bid": ticker.get("bid", price), "ask": ticker.get("ask", price),
                        "sl": sl_price, "tp1": tp1_price, "slPct": sl_pct,
                        "reason": f"[M2B:BANDWALK] ADX15:{adx_15:.0f} ER15:{er_15:.2f} Z:{z_now:+.2f} RSI:{rsi_15:.0f} Vol:{rel_vol:.1f}x",
                    }

    # ==========================================================================
    # MODE 2C: RANGE MEAN-REVERSION — Sideways Sniper (BTC, Major, Midcap, Alt)
    # ==========================================================================
    if adx_1h < 22.0 and chop_1h >= 45.0:
        z_prev = calc_zscore(c15[:-1], 20)
        long_mr = (min(z_prev, z_now) <= -1.75) and (rsi_15 <= 38.0) and (c15[-1] > o15[-1]) and ((c15[-1] - l15[-1]) / rng >= 0.55)
        short_mr = (max(z_prev, z_now) >= 1.75) and (rsi_15 >= 62.0) and (c15[-1] < o15[-1]) and ((h15[-1] - c15[-1]) / rng >= 0.55)
        mr_dir = "LONG" if long_mr else ("SHORT" if short_mr else None)

        if mr_dir and not _is_dup_reentry(mr_dir) and not _btc_headwind(mr_dir):
            sl_pct = max(0.007, min(0.014, (atr_15 * 1.05) / price))
            sl_price = price * (1.0 - sl_pct) if mr_dir == "LONG" else price * (1.0 + sl_pct)
            tp1_price = price * (1.0 + sl_pct * 1.35) if mr_dir == "LONG" else price * (1.0 - sl_pct * 1.35)

            score = 78.0
            if abs(min(z_prev, z_now) if mr_dir == "LONG" else max(z_prev, z_now)) >= 2.1: score += 6.0
            if rel_vol >= 1.15: score += 5.0

            return {
                "symbol": symbol, "direction": mr_dir, "status": "ENTRY_READY",
                "engine": "M2_IMPULSE", "score": round(score, 1), "quant": quant_power,
                "entry": price, "bid": ticker.get("bid", price), "ask": ticker.get("ask", price),
                "sl": sl_price, "tp1": tp1_price, "slPct": sl_pct,
                "reason": f"[M2C:RANGE] Z:{z_now:+.2f} RSI15:{rsi_15:.0f} ADX1H:{adx_1h} CHOP:{chop_1h} Vol:{rel_vol:.1f}x",
            }

    return None

def analyze_coin_v3(symbol, ticker, btc_1h_c, btc_15m, last_trade):
    k4h = fetch_klines(symbol, 240, 100)
    k1h = fetch_klines(symbol, 60, 100)
    k15 = fetch_klines(symbol, 15, 100)
    k5 = fetch_klines(symbol, 5, 60)
    if not (k4h and k1h and k15 and k5):
        return {"symbol": symbol, "direction": "-", "status": "NO_DATA", "reason": "Data OHLC tidak lengkap", "score": 0}

    # Gunakan CLOSED CANDLE ([:-1]) untuk seluruh perhitungan struktur
    c4, h4, l4 = k4h["c"][:-1], k4h["h"][:-1], k4h["l"][:-1]
    c1, h1, l1 = k1h["c"][:-1], k1h["h"][:-1], k1h["l"][:-1]
    o15, h15, l15, c15, v15 = k15["o"][:-1], k15["h"][:-1], k15["l"][:-1], k15["c"][:-1], k15["v"][:-1]
    o5, h5, l5, c5 = k5["o"][:-1], k5["h"][:-1], k5["l"][:-1], k5["c"][:-1]

    # --- LAPISAN 1: DETEKSI REZIM 4H & 1H ---
    ema20_4h = ema_series(c4, 20)[-1]
    ema50_1h = ema_series(c1, 50)[-1]
    adx_1h, pdi_1h, mdi_1h = calc_adx_di(h1, l1, c1, 14)
    chop_1h = calc_chop(h1, l1, c1, 14)
    er_1h = calc_er(c1, 10)
    quant_power = round((adx_1h * er_1h) / max(chop_1h, 1.0) * 100.0, 2)

    if adx_1h < 18 or chop_1h > 55 or er_1h < 0.25:
        m2_sig = analyze_engine2_impulse(symbol, ticker, k1h, k15, btc_1h_c, btc_15m, adx_1h, er_1h, chop_1h, quant_power, last_trade)
        if m2_sig:
            return m2_sig
        return {"symbol": symbol, "direction": "-", "status": "CHOPPY", "reason": f"Pasar 1H choppy (ADX:{adx_1h}, CHOP:{chop_1h}, ER:{er_1h})", "score": 0, "quant": quant_power}

    price = ticker["lastPrice"]
    if price > ema20_4h and price > ema50_1h and pdi_1h > mdi_1h:
        direction = "LONG"
    elif price < ema20_4h and price < ema50_1h and mdi_1h > pdi_1h:
        direction = "SHORT"
    else:
        m2_sig = analyze_engine2_impulse(symbol, ticker, k1h, k15, btc_1h_c, btc_15m, adx_1h, er_1h, chop_1h, quant_power, last_trade)
        if m2_sig:
            return m2_sig
        return {"symbol": symbol, "direction": "-", "status": "NO_TREND", "reason": "4H & 1H tidak searah", "score": 0, "quant": quant_power}

    # Cek Post-TP EMA7 Pullback Reset (< 6 jam)
    if last_trade and last_trade["status"] in ("TP", "BE") and last_trade["side"] == direction:
        if (time.time() * 1000 - last_trade["ts"]) < 6 * 3_600_000:
            if not has_post_tp_ema7_pullback(k15, last_trade["ts"], direction):
                return {"symbol": symbol, "direction": direction, "status": "WAIT_PULLBACK", "reason": "Baru TP arah sama, tunggu sentuh EMA7 15m", "score": 0, "quant": quant_power}

    # --- LAPISAN 2: HARD GATE VALUE ZONE & ANTI-FALLING KNIFE ---
    ema7_15 = ema_series(c15, 7)[-1]
    ema14_15 = ema_series(c15, 14)[-1]
    ema20_15 = ema_series(c15, 20)[-1]
    atr_15 = calc_atr_series(h15, l15, c15, 14)[-1] or (price * 0.005)
    rsi_15 = calc_rsi(c15, 14)
    adx_15, _, _ = calc_adx_di(h15, l15, c15, 14)

    # Hard Gate 2: Value Zone (Anti-Pucuk <= 0.85 * ATR dari EMA14/20 15M)
    dist_ema = min(abs(price - ema14_15), abs(price - ema20_15))
    if dist_ema > atr_15 * 0.85:
        m2_sig = analyze_engine2_impulse(symbol, ticker, k1h, k15, btc_1h_c, btc_15m, adx_1h, er_1h, chop_1h, quant_power, last_trade)
        if m2_sig:
            return m2_sig
        return {"symbol": symbol, "direction": direction, "status": "OVEREXTENDED", "reason": f"Jauh dari Value Zone EMA14/20 ({dist_ema/atr_15:.2f}x ATR)", "score": 0, "quant": quant_power}

    # Hard Gate 3: Sensor Anti-Falling Knife (15M atau 5M wajib struktur + body >= 60% + reclaim EMA7)
    def strong_candle(o, h, l, c, d):
        rng = max(h[-1] - l[-1], c[-1] * 0.0001)
        if d == "LONG":
            return (l[-1] >= l[-2] * 0.999) and (c[-1] > o[-1]) and ((c[-1] - l[-1]) / rng >= 0.60)
        return (h[-1] <= h[-2] * 1.001) and (c[-1] < o[-1]) and ((h[-1] - c[-1]) / rng >= 0.60)

    reclaim_ok = (c15[-1] >= ema7_15) if direction == "LONG" else (c15[-1] <= ema7_15)
    if not ((strong_candle(o15, h15, l15, c15, direction) or strong_candle(o5, h5, l5, c5, direction)) and reclaim_ok):
        return {"symbol": symbol, "direction": direction, "status": "WAIT_TRIGGER", "reason": "Belum ada pantulan body >= 60% & reclaim EMA7", "score": 0, "quant": quant_power}

    # Hard Gate 4: Wajib warna candle 15m searah (LONG = hijau, SHORT = merah)
    candle_15_ok = (c15[-1] > o15[-1]) if direction == "LONG" else (c15[-1] < o15[-1])
    if not candle_15_ok:
        return {"symbol": symbol, "direction": direction, "status": "WAIT_CANDLE15", "reason": "Candle 15m belum searah posisi", "score": 0, "quant": quant_power}

    rs = calc_rs_vs_btc(c1, btc_1h_c)

    # --- SOFT SCORING (0 - 100 POIN, ZERO FILTER STACKING) ---
    score = 0.0
    # 1. Kekuatan Tren ADX (Maks 20)
    score += 20 if adx_15 >= 25 else (14 if adx_15 >= 20 else 8)
    # 2. Kualitas Pullback RSI Cardwell + Jarak EMA (Maks 25)
    if direction == "LONG":
        rsi_pts = 15 if 45 <= rsi_15 <= 68 else (8 if 68 < rsi_15 <= 73 else 0)
    else:
        rsi_pts = 15 if 32 <= rsi_15 <= 55 else (8 if 27 <= rsi_15 < 32 else 0)
    ema_pts = 10 if dist_ema <= atr_15 * 0.45 else 5
    score += rsi_pts + ema_pts
    # 3. Relative Strength / Weakness vs BTC (Maks 20)
    rs_aligned = rs["above_ema20"] if direction == "LONG" else (not rs["above_ema20"])
    if rs_aligned:
        score += 20 if abs(rs["roc20"]) >= 0.01 else 14
    else:
        score += 5
    # 4. Volume & Spread (Maks 20 — Soft, bukan pemblokir!)
    avg_vol = sum(v15[-21:-1]) / 20.0 if len(v15) >= 21 else max(1e-9, v15[-1])
    rel_vol = v15[-1] / max(1e-9, avg_vol)
    vol_pts = 12 if rel_vol >= 1.0 else (8 if rel_vol >= 0.6 else 4)
    spr_pts = 8 if ticker["spreadPct"] <= 0.0005 else (4 if ticker["spreadPct"] <= 0.0012 else 0)
    score += vol_pts + spr_pts
    # 5. Micro-Trigger 15M + 5M serentak (Maks 15)
    s15_ok = strong_candle(o15, h15, l15, c15, direction)
    s5_ok = strong_candle(o5, h5, l5, c5, direction)
    score += 15 if (s15_ok and s5_ok) else 10

    # --- KALKULASI SL (1.3x ATR, 0.8%-1.8%) & TP1 (1.65R) ---
    sl_pct = max(0.008, min(0.018, (atr_15 * 1.3) / price))
    sl_price = price * (1.0 - sl_pct) if direction == "LONG" else price * (1.0 + sl_pct)
    tp1_price = price * (1.0 + sl_pct * 1.65) if direction == "LONG" else price * (1.0 - sl_pct * 1.65)

    # --- 3 JALUR REZIM BTC 15M (DYNAMIC THRESHOLDING) ---
    btc_tag = "BTC:NO_DATA"
    if btc_15m and len(btc_15m["c"]) >= 35:
        bh, bl, bc = btc_15m["h"][:-1], btc_15m["l"][:-1], btc_15m["c"][:-1]
        btc_ema7 = ema_series(bc, 7)[-1]
        btc_ema14 = ema_series(bc, 14)[-1]
        btc_adx15, _, _ = calc_adx_di(bh, bl, bc, 14)
        btc_chop15 = calc_chop(bh, bl, bc, 14)

        btc_bull = (bc[-1] > btc_ema14) and (btc_ema7 >= btc_ema14)
        btc_bear = (bc[-1] < btc_ema14) and (btc_ema7 <= btc_ema14)
        btc_sideways = (btc_adx15 < 20.0) or (btc_chop15 > 55.0) or (not btc_bull and not btc_bear)
        searah_btc = (not btc_sideways) and (btc_bull if direction == "LONG" else btc_bear)

        if searah_btc:
            # Jalur 1: Searah BTC (Tailwind) -> Standar APEX Longgar (Min 75)
            status = "ENTRY_READY" if score >= MIN_SCORE_ENTRY else "WATCHLIST"
            btc_tag = "BTC:SEARAH"
        elif btc_sideways:
            # Jalur 2: BTC Sideways -> Jalur Independen (ADX1H>=25, ER1H>=0.35, |RS|>=1%, Skor>=82)
            rs_ind_ok = (rs["roc20"] >= 0.01) if direction == "LONG" else (rs["roc20"] <= -0.01)
            if adx_1h >= 25.0 and er_1h >= 0.35 and rs_ind_ok and score >= 82.0:
                status = "ENTRY_READY"
                btc_tag = "BTC:SIDEWAYS-IND"
            else:
                status = "BTC_SIDEWAYS"
                btc_tag = f"BTC:SIDEWAYS(ADX1H:{adx_1h}/ER:{er_1h})"
        else:
            # Jalur 3: Melawan BTC (Headwind) -> Counter-BTC Ekstrem (|RS|>=3%, ADX1H>=30, Skor>=85)
            rs_ext_ok = (rs["roc20"] >= 0.03) if direction == "LONG" else (rs["roc20"] <= -0.03)
            if rs_ext_ok and adx_1h >= 30.0 and score >= 85.0:
                status = "ENTRY_READY"
                btc_tag = "BTC:COUNTER-KUAT"
            else:
                status = "COUNTER_BTC"
                btc_tag = "BTC:LAWAN"
    else:
        status = "ENTRY_READY" if score >= MIN_SCORE_ENTRY else "WATCHLIST"

    return {
        "symbol": symbol,
        "direction": direction,
        "status": status,
        "score": round(score, 1),
        "quant": quant_power,
        "entry": price,
        "bid": ticker.get("bid", price),
        "ask": ticker.get("ask", price),
        "sl": sl_price,
        "tp1": tp1_price,
        "slPct": sl_pct,
        "reason": f"[{btc_tag}] ADX1H:{adx_1h} CHOP:{chop_1h} RSI15:{rsi_15:.0f} RelVol:{rel_vol:.2f}x RS:{rs['roc20']*100:+.1f}%",
    }

# ==============================================================================
# EKSEKUSI TOP-OF-BOOK POSTONLY + GUARD ANTI-DISTORSI RISIKO
# ==============================================================================
def _compute_tob_entry(tob, direction, tick, fallback_offset_ticks=0):
    if direction == "LONG":
        anchor = tob["bid"] if tob["bid"] > 0 else tob["last"]
        return anchor - (tick * fallback_offset_ticks)
    anchor = tob["ask"] if tob["ask"] > 0 else tob["last"]
    return anchor + (tick * fallback_offset_ticks)

def is_coin_affordable(price, inst, equity):
    """Cek pra-screening: pastikan koin secara matematis mampu dibeli & lolos batas risiko 3%."""
    if not inst or price <= 0:
        return False
    qty_step = inst["qtyStep"]
    min_qty_usd = math.ceil(MIN_ORDER_VALUE_USDT / price / qty_step - 1e-9) * qty_step
    min_req_qty = max(inst["minOrderQty"], min_qty_usd)
    min_notional = min_req_qty * price
    max_lev = max(1, min(int(inst["maxLeverage"]), MAX_SAFE_LEVERAGE))
    # 1. Cek kapasitas margin di leverage maksimal
    if equity > 0 and (min_notional / max_lev) > (equity * 0.90):
        return False
    # 2. Cek batas risiko SL terketat (0.8% + fee 0.075%) <= 3% ekuitas
    if equity > 0 and (min_notional * 0.00875) > (equity * MAX_RISK_PER_TRADE_PCT):
        return False
    return True


def is_entry_viable(sig, inst, equity, half_size):
    is_long = sig["direction"] == "LONG"
    entry, sl, tp1 = sig["entry"], sig["sl"], sig["tp1"]
    if (is_long and not (sl < entry < tp1)) or ((not is_long) and not (tp1 < entry < sl)):
        return False
    qty_step = inst["qtyStep"]
    is_m2 = sig.get("engine") == "M2_IMPULSE"
    base_alloc = 0.20 if is_m2 else (0.35 if sig["score"] >= EXCELLENT_SCORE else 0.25)
    alloc = base_alloc * (0.5 if half_size else 1.0)
    target_margin = equity * alloc

    min_qty_usd = math.ceil(MIN_ORDER_VALUE_USDT / entry / qty_step - 1e-9) * qty_step
    min_req_qty = max(inst["minOrderQty"], min_qty_usd)
    min_notional = min_req_qty * entry
    raw_lev = math.ceil(min_notional / target_margin - 1e-9) if target_margin > 0 else 1
    lev = max(1, min(raw_lev, int(inst["maxLeverage"]), MAX_SAFE_LEVERAGE))

    notional = max(min_notional, target_margin * lev)
    qty = max(min_req_qty, math.floor(notional / entry / qty_step + 1e-9) * qty_step)
    actual_notional = qty * entry
    sl_dist_pct = abs(entry - sl) / entry
    est_loss = actual_notional * (sl_dist_pct + 0.00075)
    return not (equity > 0 and est_loss > equity * MAX_RISK_PER_TRADE_PCT)

def place_entry_v3(sig, inst, equity, available, half_size):
    sym = sig["symbol"]
    is_long = sig["direction"] == "LONG"
    side = "Buy" if is_long else "Sell"
    tick = inst["tickSize"]
    qty_step = inst["qtyStep"]

    tob = get_fresh_tob(sym, sig["entry"], sig.get("bid", 0.0), sig.get("ask", 0.0))
    entry = _compute_tob_entry(tob, sig["direction"], tick, fallback_offset_ticks=0)
    sl, tp1 = sig["sl"], sig["tp1"]

    if (is_long and not (sl < entry < tp1)) or ((not is_long) and not (tp1 < entry < sl)):
        return f"⏭️ [SKIP BRACKET] {sym} harga Top-of-Book terlalu dekat SL/TP1"

    is_m2 = sig.get("engine") == "M2_IMPULSE"
    base_alloc = 0.20 if is_m2 else (0.35 if sig["score"] >= EXCELLENT_SCORE else 0.25)
    alloc = base_alloc * (0.5 if half_size else 1.0)
    target_margin = min(equity * alloc, available * 0.90)

    min_qty_usd = math.ceil(MIN_ORDER_VALUE_USDT / entry / qty_step - 1e-9) * qty_step
    min_req_qty = max(inst["minOrderQty"], min_qty_usd)
    min_notional = min_req_qty * entry

    raw_lev = math.ceil(min_notional / target_margin - 1e-9) if target_margin > 0 else 1
    lev = max(1, min(raw_lev, int(inst["maxLeverage"]), MAX_SAFE_LEVERAGE))

    notional = max(min_notional, target_margin * lev)
    qty = max(min_req_qty, math.floor(notional / entry / qty_step + 1e-9) * qty_step)
    actual_notional = qty * entry
    req_margin = actual_notional / lev

    if req_margin > available * 0.95:
        return f"⏭️ [SKIP MODAL] {sym} butuh margin ${req_margin:.2f}, tersedia ${available:.2f}"

    # GUARD ANTI-DISTORSI RISIKO MIN-ORDER (Maks 3% ekuitas per SL)
    sl_dist_pct = abs(entry - sl) / entry
    est_loss = actual_notional * (sl_dist_pct + 0.00075)
    if equity > 0 and est_loss > equity * MAX_RISK_PER_TRADE_PCT:
        return f"⏭️ [SKIP OVER-RISK] {sym} estimasi SL ~${est_loss:.2f} ({est_loss/equity*100:.1f}%) > batas 3%"

    qty_str = round_step(qty, qty_step)
    entry_str = round_step(entry, tick)
    sl_str = round_step(sl, tick)
    tp_str = round_step(tp1, tick)

    if not LIVE_EXECUTION:
        return f"🧪 [DRY-RUN V3 TOB] {side} {sym} @ {entry_str} (Bid:{tob['bid']}/Ask:{tob['ask']}) | Qty:{qty_str} (~${actual_notional:.2f}, {lev}x) | SL:{sl_str} TP1:{tp_str}"

    bybit_signed_req("POST", "/v5/account/set-margin-mode", {"setMarginMode": "ISOLATED_MARGIN"})
    bybit_signed_req("POST", "/v5/position/set-leverage", {
        "category": "linear", "symbol": sym, "buyLeverage": str(lev), "sellLeverage": str(lev)
    })

    eng_code = get_engine_code(sig)
    order_payload = {
        "category": "linear", "symbol": sym, "side": side, "orderType": "Limit",
        "qty": qty_str, "price": entry_str, "timeInForce": "GTC",
        "stopLoss": sl_str, "takeProfit": tp_str, "tpslMode": "Full",
        "orderLinkId": f"{eng_code}_{int(time.time() * 1000)}",
    }
    res = bybit_signed_req("POST", "/v5/order/create", order_payload)
    if res["ok"]:
        return f"🚀 [LIVE V3 TOB #{res['result'].get('orderId')}] {side} {sym} @ {entry_str} (Qty:{qty_str}, {lev}x, SL:{sl_str}, TP1:{tp_str})"

    # 1x Auto-Retry Top-of-Book (1 tick di belakang) jika PostOnly tertolak pergerakan cepat
    msg_low = str(res.get("retMsg", "")).lower()
    if "postonly" in msg_low or "post only" in msg_low or "would cross" in msg_low or "170193" in msg_low:
        tob2 = get_fresh_tob(sym, sig["entry"], tob["bid"], tob["ask"])
        entry2 = _compute_tob_entry(tob2, sig["direction"], tick, fallback_offset_ticks=1)
        if (is_long and sl < entry2 < tp1) or ((not is_long) and tp1 < entry2 < sl):
            entry2_str = round_step(entry2, tick)
            order_payload["price"] = entry2_str
            res2 = bybit_signed_req("POST", "/v5/order/create", order_payload)
            if res2["ok"]:
                return f"🚀 [LIVE V3 TOB-RETRY #{res2['result'].get('orderId')}] {side} {sym} @ {entry2_str} (Qty:{qty_str}, {lev}x, SL:{sl_str}, TP1:{tp_str})"
            return f"⚠️ [GAGAL ORDER RETRY] {sym}: {res2['retMsg']}"

    return f"⚠️ [GAGAL ORDER] {sym}: {res['retMsg']}"

# ==============================================================================
# PROGRAM UTAMA
# ==============================================================================
def main():
    print(f"🚀 APEX QUANT FUTURES V3 | Mode: {'LIVE' if LIVE_EXECUTION else 'DRY-RUN'} | {now_wita_str()}")
    instruments = fetch_instruments_map()
    spot_symbols = fetch_spot_symbols()
    tickers = fetch_tickers_map()
    wallet = get_wallet()
    perf = get_performance_and_cb(wallet["equity"])
    positions = get_open_positions()
    open_orders = get_open_orders()

    exec_logs = []
    # 1. Bersihkan order antre > 20 menit atau sudah ketinggalan kereta (>= 0.60%)
    now_ms = int(time.time() * 1000)
    active_pending = []
    for o in open_orders:
        if o["reduceOnly"]:
            continue
        age_m = (now_ms - o["createdTime"]) / 60_000 if o["createdTime"] > 0 else 0
        cur_p = tickers.get(o["symbol"], {}).get("lastPrice", 0)
        away_pct = 0.0
        if cur_p > 0 and o["price"] > 0:
            away_pct = ((cur_p - o["price"]) / o["price"]) if o["side"] == "Buy" else ((o["price"] - cur_p) / o["price"])

        if age_m >= 20 or away_pct >= KETINGGALAN_KERETA_PCT:
            alasan = f"TIMEOUT {age_m:.0f}m" if age_m >= 20 else f"KETINGGALAN KERETA {away_pct*100:.2f}%"
            if cancel_order(o["symbol"], o["orderId"]):
                exec_logs.append(f"🧹 [BATAL {alasan}] {o['symbol']} #{o['orderId']}")
                continue
        active_pending.append(o)

    # 2. Kawal Posisi Aktif (Profit Lock MFE 2-Tahap)
    pos_logs, has_pos_action = manage_positions_mfe(positions, instruments)
    exec_logs.extend(pos_logs)

    has_real_action = has_pos_action
    if perf["recentTrades"]:
        post_sheets({"action": "SYNC_TRADES", "trades": perf["recentTrades"]})
    if perf["byCoin"]:
        post_sheets({"action": "SYNC_KANDANG", "byCoin": perf["byCoin"]})
    active_kandang, released_kandang = fetch_kandang_from_sheets()

    coin_stat_map = {c["symbol"]: c for c in perf["byCoin"]}
    coin_tier_map = {s: classify_coin_tier(s, coin_stat_map.get(s), released_kandang) for s in set(coin_stat_map) | released_kandang}
    tiered_symbols = {s for s, t in coin_tier_map.items() if t in ("VIP", "PRE_VIP", "PRE_KANDANG", "EX_KANDANG")}
    held_symbols = {p["symbol"] for p in positions}

    # 3. Screener Top 10 Full Koin NORMAL (mampu beli, bebas hold, cooldown SL, Kandang, & koin berkasta)
    excluded = set(perf["slCooldowns"].keys()) | set(active_kandang.keys()) | held_symbols
    candidates_normal = sorted(
        [
            t for t in tickers.values()
            if t["turnover24h"] >= 20_000_000
            and t["symbol"] not in excluded
            and t["symbol"] not in tiered_symbols
            and is_crypto_spot_backed(t["symbol"], spot_symbols)
            and is_coin_affordable(t["lastPrice"], instruments.get(t["symbol"]), wallet["equity"])
        ],
        key=lambda x: x["turnover24h"], reverse=True,
    )[:SCREENER_TOP_N]

    # Kelompok Koin Berkasta (VIP, Pre-VIP, Pre-Kandang, Ex-Kandang) dianalisa terpisah di luar 10 slot Normal
    candidates_tiered = [
        tickers[sym] for sym in tiered_symbols
        if sym not in excluded
        and sym in tickers
        and is_coin_affordable(tickers[sym]["lastPrice"], instruments.get(sym), wallet["equity"])
    ]

    btc_1h = fetch_klines("BTCUSDT", 60, 100)
    btc_1h_c = btc_1h["c"][:-1] if btc_1h else []
    btc_15m = fetch_klines("BTCUSDT", 15, 60)

    results = []
    for t in (candidates_normal + candidates_tiered):
        sym = t["symbol"]
        if sym not in instruments:
            continue
        res = analyze_coin_v3(sym, t, btc_1h_c, btc_15m, perf["lastTradeByCoin"].get(sym))
        results.append(res)
        time.sleep(0.1)

    # Adu Kuantitatif: urutkan gabungan (Normal + Berkasta), lalu potong Top 10 (geser dari bawah)
    tier_order = {"VIP": 1, "PRE_VIP": 2, "NORMAL": 3, "PRE_KANDANG": 4, "EX_KANDANG": 5}
    results.sort(
        key=lambda r: (
            get_priority_rank(coin_tier_map.get(r["symbol"], "NORMAL"), r["score"]),
            -r["score"],
            -r.get("quant", 0.0),
            tier_order.get(coin_tier_map.get(r["symbol"], "NORMAL"), 3),
        )
    )
    results = results[:SCREENER_TOP_N]

    ready = sorted([r for r in results if r["status"] == "ENTRY_READY"], key=lambda x: x["score"], reverse=True)

    # 4. Eksekusi (Patuhi Circuit Breaker, Kasta & Slot Preemption)
    ready.sort(
        key=lambda r: (
            get_priority_rank(coin_tier_map.get(r["symbol"], "NORMAL"), r["score"]),
            -r["score"],
            -r.get("quant", 0.0),
        )
    )
    if perf["coolingActive"]:
        exec_logs.append(f"🧊 [CIRCUIT BREAKER] Jeda {perf['coolingHoursLeft']:.1f}j (ConsecSL:{perf['consecLosses']}, Today:${perf['todayPnl']:.2f})")
    else:
        active_cnt = len(positions) + len(active_pending)
        free_avail = wallet["available"]
        for sig in ready:
            sym = sig["symbol"]
            tier = coin_tier_map.get(sym, "NORMAL")
            is_tier_ok = (
                (sig["score"] >= EXCELLENT_SCORE and len(ready) == 1) if tier == "EX_KANDANG"
                else (sig["score"] >= EXCELLENT_SCORE if tier == "PRE_KANDANG" else True)
            )
            if (
                not is_tier_ok
                or any(p["symbol"] == sym for p in positions)
                or any(o["symbol"] == sym for o in active_pending)
            ):
                continue
            if active_cnt >= MAX_CONCURRENT_POSITIONS and active_pending:
                if not is_entry_viable(sig, instruments[sym], wallet["equity"], perf["halfSize"]):
                    continue
                old = active_pending.pop(0)
                if cancel_order(old["symbol"], old["orderId"]):
                    active_cnt -= 1
                    has_real_action = True
                    exec_logs.append(f"♻️ [SLOT PREEMPTION] Batal {old['symbol']} demi {sym} ({sig['score']}/100)")
            if active_cnt < MAX_CONCURRENT_POSITIONS:
                msg = place_entry_v3(sig, instruments[sym], wallet["equity"], free_avail, perf["halfSize"])
                exec_logs.append(msg)
                if msg.startswith(("🚀", "🧪")):
                    active_cnt += 1
                    has_real_action = True
                    is_m2 = sig.get("engine") == "M2_IMPULSE"
                    base_alloc = 0.20 if is_m2 else (0.35 if sig["score"] >= EXCELLENT_SCORE else 0.25)
                    alloc_used = base_alloc * (0.5 if perf["halfSize"] else 1.0)
                    free_avail = max(0.0, free_avail - (wallet["equity"] * alloc_used))

    # 5. Output Log & GitHub Step Summary
    print(f"💰 Saldo: ${wallet['equity']:.2f} (Free: ${wallet['available']:.2f}) | WR: {perf['wr']:.1f}% ({perf['wins']}W/{perf['losses']}L)")
    for r in results:
        print(f"  - {r['symbol']} ({r.get('direction', '-')}): [{r['status']}] Skor {r['score']} | {r['reason']} | {get_engine_label(r)}")
    for l in exec_logs:
        print(" ", l)

    summary_path = os.getenv("GITHUB_STEP_SUMMARY", "").strip()
    if summary_path:
        lines = [
            f"### 🤖 APEX QUANT FUTURES V3 ({now_wita_str()})",
            f"- **Saldo:** `${wallet['equity']:.2f}` (Free: `${wallet['available']:.2f}`) | **WR (50 Trade):** `{perf['wr']:.1f}%` (`{perf['wins']}W/{perf['losses']}L`)",
            f"- **Today PnL:** `${perf['todayPnl']:+.2f}` | **CB:** `{'COOLING ' + str(round(perf['coolingHoursLeft'],1)) + 'j' if perf['coolingActive'] else 'AMAN'}`",
            "", "| Pair | Kasta | Arah | Status | Skor | Diagnosa | Mesin |", "| :--- | :---: | :---: | :---: | :---: | :--- | :---: |",
            *[
                f"| {r['symbol']} | {get_tier_badge(coin_tier_map.get(r['symbol'], 'NORMAL'))} | {r.get('direction', '-')} | {r['status']} | {r['score']} | {r['reason']} | {get_engine_label(r)} |"
                for r in results
            ],
            "", "#### ⚡ Log Aksi", *[f"- {l}" for l in (exec_logs or ["Tidak ada aksi baru"])], "\n",
        ]
        with open(summary_path, "a", encoding="utf-8") as f:
            f.write("\n".join(lines))

    # Sinkronisasi posisi aktif & saldo tiap 5 menit untuk live monitor AI Studio
    live_positions = get_open_positions() if has_real_action else positions
    live_wallet = get_wallet() if has_real_action else wallet
    post_sheets({
        "action": "SYNC_LIVE",
        "tanggal": now_wita_str(),
        "mode_data": "LIVE" if LIVE_EXECUTION else "DRY-RUN",
        "equity": round(live_wallet["equity"], 2),
        "available": round(live_wallet["available"], 2),
        "positions": live_positions,
    })

    if has_real_action:
        post_sheets({
            "tanggal": now_wita_str(),
            "mode_data": "LIVE",
            "saldo_usdt": round(wallet["equity"], 2),
            "surplus_usdt": round(perf["surplusUsdt"], 2),
            "win_rate_pct": round(perf["wr"], 1),
            "menang_kalah": f"{perf['wins']}W/{perf['losses']}L",
            "aksi": " | ".join([l for l in exec_logs if not l.startswith("📌")]),
            "sinyal_layak": len(ready),
            "daftar_sinyal": [
                {
                    "pair": r["symbol"], "dir": r["direction"], "status": r["status"], "skor": r["score"],
                    "entry": r["entry"], "sl": r["sl"], "tp1": r["tp1"],
                    "tp2": r["entry"] * (1 + r["slPct"] * 2.65) if r["direction"] == "LONG" else r["entry"] * (1 - r["slPct"] * 2.65),
                    "netRRR": 1.65,
                }
                for r in ready
            ],
        })

if __name__ == "__main__":
    main()
