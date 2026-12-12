# ==============================================================================
# APEX DEDICATED V5 — BYBIT LINEAR PERPETUAL (100% DETERMINISTIK)
# ==============================================================================
# Juara Backtest 360 Hari (+151.2% | PF 1.50 | Max SL 5x | Max DD -29.0%)
# - Pool Koin     : Top 7 (NEAR, ETH, SUI, XRP, BNB, LINK, AVAX) + BTC (Filter)
# - Dedicated Slot: 1 Slot M1 (2-Layer BB 8%) + 1 Slot M2 (ST-1H Aligned 3.0%)
# - Scaling Slot 3: Saldo >= $30.00 -> +1 Slot M1 (2 BB + 1 ST-1H)
# - Eksekusi      : Hybrid Anti-Miss (L1 Market + L2/TP PostOnly + SL Market)
# - Proteksi      : Leverage 10x Isolated + Rem Crash BTC 4H + Auto DD Brake 15%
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

INITIAL_CAPITAL_USDT = float(os.getenv("INITIAL_CAPITAL_USDT", "14.5"))
PEAK_EQUITY_FLOOR = float(os.getenv("PEAK_EQUITY_USDT", str(INITIAL_CAPITAL_USDT)))

TOP7_COINS = ["NEARUSDT", "ETHUSDT", "SUIUSDT", "XRPUSDT", "BNBUSDT", "LINKUSDT", "AVAXUSDT"]
LEVERAGE = 10
RISK_M1_BB = 0.08          # 8.0% risiko Mesin 1 (2-Layer Scaled BB)
RISK_M2_ST = 0.03          # 3.0% risiko Mesin 2 (Supertrend 1H Aligned 4H)
SLOT_3_THRESHOLD = 30.0    # Saldo >= $30.00 -> Slot M1 naik dari 1 menjadi 2
DD_BRAKE_PCT = 0.15        # Drawdown >= 15% -> Risk otomatis 0.5x (Half-Size)
MIN_ORDER_USD = 5.0

# ==============================================================================
# UTILITAS WAKTU & API BYBIT V5
# ==============================================================================
def now_wita_str():
    return datetime.now(timezone(timedelta(hours=8))).strftime("%Y-%m-%d %H:%M:%S WITA")

def _headers(extra=None):
    h = {"Accept": "application/json", "User-Agent": "ApexDedicatedV5/1.0"}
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
# DATA PASAR & INDIKATOR KUANTITATIF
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

def rsi_last(c, period=14):
    gains = [max(c[i] - c[i - 1], 0.0) for i in range(1, len(c))]
    losses = [max(c[i - 1] - c[i], 0.0) for i in range(1, len(c))]
    ag, al = wilder_rma(gains, period)[-1], wilder_rma(losses, period)[-1]
    if ag is None or al is None: return 50.0
    return (100.0 if ag > 0 else 50.0) if al <= 1e-12 else 100.0 - (100.0 / (1.0 + ag / al))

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
        if tv is None or tv <= 1e-12: continue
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
        if atr[i] is None: continue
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

# ==============================================================================
# AKUN, DETEKSI MESIN POSISI & AUTO DD BRAKE (STATELESS)
# ==============================================================================
def get_wallet():
    r = bybit_signed_req("GET", "/v5/account/wallet-balance", {"accountType": "UNIFIED", "coin": "USDT"})
    if not r["ok"] or not r["result"].get("list"):
        return {"equity": INITIAL_CAPITAL_USDT, "available": INITIAL_CAPITAL_USDT}
    acct = r["result"]["list"][0]
    usdt = next((c for c in acct.get("coin", []) if c.get("coin") == "USDT"), {})
    eq = float(usdt.get("equity") or usdt.get("walletBalance") or INITIAL_CAPITAL_USDT)
    av = float(acct.get("totalAvailableBalance") or eq)
    return {"equity": eq if eq > 0 else INITIAL_CAPITAL_USDT, "available": max(0.0, av)}

def get_positions_and_orders():
    rp = bybit_signed_req("GET", "/v5/position/list", {"category": "linear", "settleCoin": "USDT"})
    ro = bybit_signed_req("GET", "/v5/order/realtime", {"category": "linear", "settleCoin": "USDT"})
    rh = bybit_signed_req("GET", "/v5/order/history", {"category": "linear", "orderStatus": "Filled", "limit": 50})

    orders = ro["result"].get("list", []) if ro["ok"] else []
    hist = rh["result"].get("list", []) if rh["ok"] else []

    # Deteksi asal mesin tiap simbol dari orderLinkId terakhir yang terisi (M1_ vs M2_)
    engine_map = {}
    for o in hist:
        sym = o.get("symbol", "")
        lid = str(o.get("orderLinkId") or "")
        if sym and sym not in engine_map:
            if lid.startswith("M1_"): engine_map[sym] = "M1"
            elif lid.startswith("M2_"): engine_map[sym] = "M2"

    positions = []
    if rp["ok"]:
        for p in rp["result"].get("list", []):
            sz = float(p.get("size") or 0)
            if sz > 0 and p.get("side") != "None":
                sym = p["symbol"]
                # Fallback: jika ada order terbuka M1_L2 / M1_TP, pasti milik M1
                eng = engine_map.get(sym)
                if not eng:
                    has_m1_ord = any(
                        o.get("symbol") == sym and str(o.get("orderLinkId") or "").startswith("M1_")
                        for o in orders
                    )
                    eng = "M1" if has_m1_ord else "M2"
                positions.append({
                    "symbol": sym, "side": p["side"], "dir": "LONG" if p["side"] == "Buy" else "SHORT",
                    "size": sz, "avgPrice": float(p.get("avgPrice") or 0),
                    "markPrice": float(p.get("markPrice") or 0),
                    "unrealisedPnl": float(p.get("unrealisedPnl") or 0),
                    "stopLoss": float(p.get("stopLoss") or 0), "engine": eng,
                })
    return positions, orders

def get_perf_and_dd_brake(equity):
    r = bybit_signed_req("GET", "/v5/position/closed-pnl", {"category": "linear", "limit": 50})
    lst = r["result"].get("list", []) if r["ok"] else []
    rh = bybit_signed_req("GET", "/v5/order/history", {"category": "linear", "orderStatus": "Filled", "limit": 50})
    eng_entries = [
        {"sym": o.get("symbol", ""), "ts": int(o.get("createdTime") or 0), "eng": str(o.get("orderLinkId") or "").split("_")[0]}
        for o in (rh["result"].get("list", []) if rh["ok"] else [])
        if str(o.get("orderLinkId") or "").startswith(("M1_", "M2_"))
    ]

    # Rekonstruksi puncak saldo historis (peak equity) secara stateless untuk Auto DD Brake 15%
    peak = max(PEAK_EQUITY_FLOOR, equity)
    sim_eq = equity
    wins, losses, recent_trades = 0, 0, []
    for it in lst:
        pnl = float(it.get("closedPnl") or 0)
        sim_eq -= pnl
        if sim_eq > peak:
            peak = sim_eq
        if pnl > 0: wins += 1
        elif pnl < 0: losses += 1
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

    dd_pct = (peak - equity) / peak if peak > 0 else 0.0
    dd_brake_on = dd_pct >= DD_BRAKE_PCT
    tot = wins + losses
    return {
        "peak": peak, "dd_pct": dd_pct, "dd_brake": dd_brake_on,
        "dd_mult": 0.5 if dd_brake_on else 1.0,
        "wins": wins, "losses": losses, "wr": (wins / tot * 100.0) if tot > 0 else 0.0,
        "recentTrades": list(reversed(recent_trades)),
    }

# ==============================================================================
# EKSEKUSI ORDER BYBIT V5 (HYBRID ANTI-MISS & MANAJEMEN POSISI)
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

def place_m1_tp_postonly(sym, pos_dir, qty_str, mid_px, ticker, inst):
    side = "Sell" if pos_dir == "LONG" else "Buy"
    tick = inst["tickSize"]
    # Jika harga pasar sudah melewati target Mid BB -> tutup Market langsung untuk amankan profit
    if (pos_dir == "LONG" and ticker["bid"] >= mid_px) or (pos_dir == "SHORT" and ticker["ask"] <= mid_px):
        _, msg = close_market_reduce(sym, pos_dir, qty_str, "M1_TP_MKT")
        return msg
    px_str = round_step(mid_px, tick)
    if not LIVE_EXECUTION:
        return f"🧪 [DRY-RUN M1 TP] {side} {sym} @ {px_str} (Qty:{qty_str} PostOnly)"
    payload = {
        "category": "linear", "symbol": sym, "side": side, "orderType": "Limit",
        "qty": qty_str, "price": px_str, "timeInForce": "PostOnly", "reduceOnly": True,
        "orderLinkId": f"M1_TP_{int(time.time()*1000)}",
    }
    r = bybit_signed_req("POST", "/v5/order/create", payload)
    if r["ok"]:
        return f"🎯 [M1 TP POSTONLY] {sym} @ {px_str} Qty:{qty_str}"
    # Auto-retry 1x dengan GTC jika PostOnly tertolak pergerakan cepat
    payload["timeInForce"] = "GTC"
    payload["orderLinkId"] = f"M1_TPG_{int(time.time()*1000)}"
    r2 = bybit_signed_req("POST", "/v5/order/create", payload)
    return f"🎯 [M1 TP GTC] {sym} @ {px_str} Qty:{qty_str}" if r2["ok"] else f"⚠️ [GAGAL M1 TP] {sym}: {r2['retMsg']}"

def manage_active_positions(positions, orders, market_data, tickers, instruments):
    logs, has_action = [], False
    held_syms = {p["symbol"] for p in positions}

    # 1. Bersihkan order yatim (sisa M1_L2 / M1_TP pada koin yang posisinya sudah tertutup)
    for o in orders:
        sym = o.get("symbol", "")
        lid = str(o.get("orderLinkId") or "")
        if sym in TOP7_COINS and sym not in held_syms and lid.startswith(("M1_", "M2_")):
            if cancel_order(sym, o["orderId"]):
                logs.append(f"🧹 [CLEAN ORPHAN] Batal order sisa {sym} ({lid})")
                has_action = True

    # 2. Kawal Posisi Aktif M1 (Update Mid BB TP) & M2 (Exit Flip Supertrend 1H)
    for pos in positions:
        sym, eng, d = pos["symbol"], pos["engine"], pos["dir"]
        md = market_data.get(sym)
        inst = instruments.get(sym)
        if not md or not inst:
            logs.append(f"📌 [EXTERNAL] {sym} {d} | Qty:{pos['size']} | PnL:${pos['unrealisedPnl']:+.2f} (Di luar Top 7, tidak disentuh V5)")
            continue
        qty_str = round_step(pos["size"], inst["qtyStep"])
        pnl_pct = ((pos["markPrice"] - pos["avgPrice"]) / pos["avgPrice"] * 100.0) if d == "LONG" else ((pos["avgPrice"] - pos["markPrice"]) / pos["avgPrice"] * 100.0)
        logs.append(f"📌 [{eng}] {sym} {d} | Qty:{qty_str} | PnL:{pnl_pct:+.2f}% (${pos['unrealisedPnl']:+.2f}) | SL:{pos['stopLoss']}")

        if eng == "M1":
            # Sinkronkan order TP PostOnly di Mid BB terbaru & pastikan qty sesuai (termasuk jika L2 baru terisi)
            mid_px = md["mid"]
            tp_orders = [o for o in orders if o.get("symbol") == sym and o.get("reduceOnly")]
            need_replace = True
            if len(tp_orders) == 1:
                cur_tp_px = float(tp_orders[0].get("price") or 0)
                cur_tp_qty = float(tp_orders[0].get("qty") or 0)
                if cur_tp_px > 0 and abs(cur_tp_px - mid_px) / mid_px < 0.002 and abs(cur_tp_qty - pos["size"]) <= inst["qtyStep"]:
                    need_replace = False
            if need_replace:
                for o in tp_orders:
                    cancel_order(sym, o["orderId"])
                logs.append(place_m1_tp_postonly(sym, d, qty_str, mid_px, tickers[sym], inst))
                has_action = True

        elif eng == "M2":
            # Exit Mesin 2 saat Supertrend 1H berbalik arah pada candle tertutup
            st_flip_exit = (d == "LONG" and md["st_dir"] == -1) or (d == "SHORT" and md["st_dir"] == 1)
            if st_flip_exit:
                ok, msg = close_market_reduce(sym, d, qty_str, "M2_ST_EXIT")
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

def calc_sizing(sym, entry_px, sl_dist, risk_pct, dd_mult, equity, available, total_slots, inst):
    eff_lev = min(LEVERAGE, inst["maxLev"])
    margin_per_slot = min((equity / float(total_slots)) * 0.95, available * 0.90)
    coin_min_notional = max(inst["minNotional"], inst["minQty"] * entry_px)
    max_notional = margin_per_slot * float(eff_lev)
    if max_notional < coin_min_notional:
        return None
    liq_dist = entry_px * (0.85 / float(eff_lev))
    eff_sl_dist = min(sl_dist, liq_dist)
    target_notional = (equity * risk_pct * dd_mult) / max(eff_sl_dist / entry_px, 0.005)
    notional = max(coin_min_notional, min(target_notional, max_notional))
    return eff_lev, eff_sl_dist, notional, coin_min_notional

def execute_m1_entry(cand, equity, available, total_slots, dd_mult, inst, ticker):
    sym, d, px = cand["sym"], cand["d"], ticker["last"]
    sized = calc_sizing(sym, px, cand["sl_dist"], RISK_M1_BB, dd_mult, equity, available, total_slots, inst)
    if not sized:
        return False, f"⏭️ [SKIP M1] {sym} margin slot tidak cukup untuk min order"
    lev, eff_sl, full_notional, min_notional = sized

    sl_px = (px - eff_sl) if d == "LONG" else (px + eff_sl)
    l2_px = cand["lo3"] if d == "LONG" else cand["up3"]
    side = "Buy" if d == "LONG" else "Sell"

    # Bagi 50% Layer 1 (Market) & 50% Layer 2 (Limit PostOnly BB 3.0)
    l1_notional = max(min_notional, full_notional * 0.5)
    l2_notional = max(0.0, full_notional - l1_notional)
    q1 = max(inst["minQty"], math.floor((l1_notional / px) / inst["qtyStep"]) * inst["qtyStep"])
    q1_str = round_step(q1, inst["qtyStep"])
    sl_str = round_step(sl_px, inst["tickSize"])
    tp_str = round_step(cand["mid"], inst["tickSize"])

    if not LIVE_EXECUTION:
        return True, f"🧪 [DRY-RUN M1 ENTRY] {d} {sym} L1 Market Qty:{q1_str} (~${q1*px:.2f}, {lev}x) | SL:{sl_str} | TP:{tp_str} | L2:{round_step(l2_px, inst['tickSize'])}"

    setup_margin_and_lev(sym, lev)
    r1 = bybit_signed_req("POST", "/v5/order/create", {
        "category": "linear", "symbol": sym, "side": side, "orderType": "Market",
        "qty": q1_str, "stopLoss": sl_str, "tpslMode": "Full",
        "orderLinkId": f"M1_L1_{int(time.time()*1000)}",
    })
    if not r1["ok"]:
        return False, f"⚠️ [GAGAL M1 L1] {sym}: {r1['retMsg']}"
    time.sleep(0.5)

    extra_notes = []
    # Pasang Layer 2 (Limit PostOnly di BB 3.0) jika nominal cukup & masih di sisi aman SL
    l2_valid = (d == "LONG" and sl_px < l2_px < ticker["bid"]) or (d == "SHORT" and ticker["ask"] < l2_px < sl_px)
    if l2_valid and l2_notional >= min_notional:
        q2 = max(inst["minQty"], math.floor((l2_notional / l2_px) / inst["qtyStep"]) * inst["qtyStep"])
        r2 = bybit_signed_req("POST", "/v5/order/create", {
            "category": "linear", "symbol": sym, "side": side, "orderType": "Limit",
            "qty": round_step(q2, inst["qtyStep"]), "price": round_step(l2_px, inst["tickSize"]),
            "timeInForce": "PostOnly", "orderLinkId": f"M1_L2_{int(time.time()*1000)}",
        })
        extra_notes.append(f"L2@{round_step(l2_px, inst['tickSize'])}" if r2["ok"] else "L2_Skip")

    # Pasang TP awal di Mid BB (Limit PostOnly reduceOnly)
    place_m1_tp_postonly(sym, d, q1_str, cand["mid"], ticker, inst)
    return True, f"🚀 [LIVE M1] {d} {sym} L1 Market Qty:{q1_str} ({lev}x) | SL:{sl_str} | TP:{tp_str} | {' '.join(extra_notes)}"

def execute_m2_entry(cand, equity, available, total_slots, dd_mult, inst, ticker):
    sym, d, px = cand["sym"], cand["d"], ticker["last"]
    sized = calc_sizing(sym, px, cand["sl_dist"], RISK_M2_ST, dd_mult, equity, available, total_slots, inst)
    if not sized:
        return False, f"⏭️ [SKIP M2] {sym} margin slot tidak cukup untuk min order"
    lev, eff_sl, notional, _ = sized

    sl_px = (px - eff_sl) if d == "LONG" else (px + eff_sl)
    side = "Buy" if d == "LONG" else "Sell"
    q = max(inst["minQty"], math.floor((notional / px) / inst["qtyStep"]) * inst["qtyStep"])
    q_str, sl_str = round_step(q, inst["qtyStep"]), round_step(sl_px, inst["tickSize"])

    if not LIVE_EXECUTION:
        return True, f"🧪 [DRY-RUN M2 ST-1H] {d} {sym} Market Qty:{q_str} (~${q*px:.2f}, {lev}x) | SL:{sl_str}"

    setup_margin_and_lev(sym, lev)
    r = bybit_signed_req("POST", "/v5/order/create", {
        "category": "linear", "symbol": sym, "side": side, "orderType": "Market",
        "qty": q_str, "stopLoss": sl_str, "tpslMode": "Full",
        "orderLinkId": f"M2_ST_{int(time.time()*1000)}",
    })
    if r["ok"]:
        return True, f"⚡ [LIVE M2 ST-1H] {d} {sym} Market Qty:{q_str} ({lev}x) | SL:{sl_str}"
    return False, f"⚠️ [GAGAL M2] {sym}: {r['retMsg']}"

# ==============================================================================
# PROGRAM UTAMA
# ==============================================================================
def main():
    print(f"🤖 APEX DEDICATED V5 | Mode: {'LIVE' if LIVE_EXECUTION else 'DRY-RUN'} | {now_wita_str()}")
    instruments = fetch_instruments()
    tickers = fetch_tickers()
    wallet = get_wallet()
    perf = get_perf_and_dd_brake(wallet["equity"])
    positions, orders = get_positions_and_orders()

    # 1. Tarik Data BTC (Rem Crash/Pump 4 Jam >= 2.5%) & Top 7 Koin (1H & 4H Closed Candle)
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
        h1, l1, c1 = k1["h"][:-1], k1["l"][:-1], k1["c"][:-1]
        c4 = k4["c"][:-1]
        ema200_1h = ema_series(c1, 200)[-1]
        ema200_4h = ema_series(c4, 200)[-1]
        atr1 = atr_series(h1, l1, c1, 14)[-1]
        st_dir, st_val = supertrend_series(h1, l1, c1, 10, 3.0)
        if any(x is None for x in (ema200_1h, ema200_4h, atr1, st_val[-1])):
            continue

        win20 = c1[-20:]
        mid = sum(win20) / 20.0
        std = math.sqrt(sum((x - mid) ** 2 for x in win20) / 20.0)
        rsi_v = rsi_last(c1, 14)
        quant = (adx_last(h1, l1, c1, 14) * er_last(c1, 10)) / max(chop_last(h1, l1, c1, 14), 1.0) * 100.0

        market_data[sym] = {
            "c": c1[-1], "c4": c4[-1], "ema200_1h": ema200_1h, "ema200_4h": ema200_4h,
            "atr": atr1, "rsi": rsi_v, "mid": mid, "std": std, "quant": quant,
            "up2": mid + 2.0 * std, "lo2": mid - 2.0 * std, "up3": mid + 3.0 * std, "lo3": mid - 3.0 * std,
            "st_dir": st_dir[-1], "st_prev": st_dir[-2], "st_val": st_val[-1],
        }
        time.sleep(0.05)

    # 2. Kawal Posisi Aktif & Bersihkan Order Yatim
    exec_logs, has_action = manage_active_positions(positions, orders, market_data, tickers, instruments)
    if perf["recentTrades"]:
        post_sheets({"action": "SYNC_TRADES", "trades": perf["recentTrades"]})

    # 3. Hitung Dedicated Slot Dinamis (Saldo >= $30 -> M1 jadi 2 Slot)
    eq = wallet["equity"]
    m1_max = 2 if eq >= SLOT_3_THRESHOLD else 1
    m2_max = 1
    total_slots = m1_max + m2_max

    held_syms = {p["symbol"] for p in positions}
    m1_open = sum(1 for p in positions if p["engine"] == "M1")
    m2_open = sum(1 for p in positions if p["engine"] == "M2")

    # 4. Scan Kandidat Mesin 1 (2-Layer BB) & Mesin 2 (ST-1H Aligned 4H)
    cands_m1, cands_m2 = [], []
    for sym, md in market_data.items():
        if sym in held_syms or sym not in instruments or sym not in tickers:
            continue
        # Sinyal Mesin 1: 2-Layer Scaled BB + EMA200 + RSI + Rem BTC
        d1 = None
        if (not btc_crash) and md["c"] > md["ema200_1h"] and md["c"] < md["lo2"] and md["rsi"] < 32.0:
            d1 = "LONG"
        elif (not btc_pump) and md["c"] < md["ema200_1h"] and md["c"] > md["up2"] and md["rsi"] > 68.0:
            d1 = "SHORT"
        if d1:
            cands_m1.append({
                "sym": sym, "d": d1, "sl_dist": max(md["atr"] * 3.0, md["c"] * 0.015),
                "mid": md["mid"], "up3": md["up3"], "lo3": md["lo3"], "quant": md["quant"],
            })

        # Sinyal Mesin 2: Flip Supertrend 1H searah EMA200 1H & 4H
        d2 = None
        if md["st_dir"] == 1 and md["st_prev"] == -1 and md["c"] > md["ema200_1h"] and md["c4"] > md["ema200_4h"]:
            d2 = "LONG"
        elif md["st_dir"] == -1 and md["st_prev"] == 1 and md["c"] < md["ema200_1h"] and md["c4"] < md["ema200_4h"]:
            d2 = "SHORT"
        if d2:
            cands_m2.append({
                "sym": sym, "d": d2,
                "sl_dist": max(abs(md["c"] - md["st_val"]), md["atr"] * 1.5, md["c"] * 0.01),
                "quant": md["quant"],
            })

    # 5. Eksekusi Sesuai Prioritas Full Quant & Jatah Slot Masing-Masing Mesin
    free_avail = wallet["available"]
    cands_m1.sort(key=lambda x: -x["quant"])
    for c in cands_m1:
        if m1_open >= m1_max:
            break
        ok, msg = execute_m1_entry(c, eq, free_avail, total_slots, perf["dd_mult"], instruments[c["sym"]], tickers[c["sym"]])
        exec_logs.append(msg)
        if ok:
            m1_open += 1
            held_syms.add(c["sym"])
            has_action = True
            free_avail = max(0.0, free_avail - (eq / float(total_slots)))

    cands_m2.sort(key=lambda x: -x["quant"])
    for c in cands_m2:
        if m2_open >= m2_max:
            break
        if c["sym"] in held_syms:
            continue
        ok, msg = execute_m2_entry(c, eq, free_avail, total_slots, perf["dd_mult"], instruments[c["sym"]], tickers[c["sym"]])
        exec_logs.append(msg)
        if ok:
            m2_open += 1
            held_syms.add(c["sym"])
            has_action = True
            free_avail = max(0.0, free_avail - (eq / float(total_slots)))

    # 6. Output Log, GitHub Summary & Sync Google Sheets
    brake_str = f"AKTIF (0.5x | DD -{perf['dd_pct']*100:.1f}%)" if perf["dd_brake"] else f"AMAN (DD -{perf['dd_pct']*100:.1f}%)"
    btc_str = "CRASH BLOCK" if btc_crash else ("PUMP BLOCK" if btc_pump else f"AMAN ({btc_chg*100:+.2f}%)")
    print(f"💰 Saldo: ${eq:.2f} (Peak: ${perf['peak']:.2f}) | Slot M1:{m1_open}/{m1_max} M2:{m2_open}/{m2_max} | DD Brake: {brake_str} | BTC 4H: {btc_str}")
    for l in exec_logs:
        print(" ", l)

    summary_path = os.getenv("GITHUB_STEP_SUMMARY", "").strip()
    if summary_path:
        lines = [
            f"### 🤖 APEX DEDICATED V5 ({now_wita_str()})",
            f"- **Saldo:** `${eq:.2f}` (Free: `${wallet['available']:.2f}` | Peak: `${perf['peak']:.2f}`) | **WR (50 Trd):** `{perf['wr']:.1f}%` (`{perf['wins']}W/{perf['losses']}L`)",
            f"- **Dedicated Slot:** M1 (`2-Layer BB`): `{m1_open}/{m1_max}` | M2 (`ST-1H`): `{m2_open}/{m2_max}` | **Auto DD Brake:** `{brake_str}` | **BTC 4H:** `{btc_str}`",
            "", "| Pair | Close 1H | EMA200 1H | RSI 14 | ST-1H | Quant | Status |",
            "| :--- | :---: | :---: | :---: | :---: | :---: | :---: |",
            *[
                f"| {s} | {md['c']:.4f} | {'DI ATAS' if md['c']>md['ema200_1h'] else 'DI BAWAH'} | {md['rsi']:.1f} | {'BULL' if md['st_dir']==1 else 'BEAR'} | {md['quant']:.1f} | {'HOLD' if s in held_syms else 'WAIT'} |"
                for s, md in market_data.items()
            ],
            "", "#### ⚡ Log Aksi", *[f"- {l}" for l in (exec_logs or ["Tidak ada aksi baru"])], "\n",
        ]
        with open(summary_path, "a", encoding="utf-8") as f:
            f.write("\n".join(lines))

    live_pos, _ = get_positions_and_orders() if has_action else (positions, orders)
    live_wal = get_wallet() if has_action else wallet
    post_sheets({
        "action": "SYNC_LIVE", "tanggal": now_wita_str(),
        "mode_data": "LIVE" if LIVE_EXECUTION else "DRY-RUN",
        "equity": round(live_wal["equity"], 2), "available": round(live_wal["available"], 2),
        "positions": live_pos,
    })

if __name__ == "__main__":
    main()
