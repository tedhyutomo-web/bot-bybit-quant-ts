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
# UJI 730 HARI — LAPIS 3: MESIN JAM KOSONG 73,2% (STATARB & WEEKEND MOMENTUM)
# ==============================================================================
# Menguji 2 mesin strategi ortogonal yang berjalan DI LUAR jam kerja F3 COMBO
# (Senin-Jumat 07:00-16:00 UTC) di atas kolateral UTA $60 yang sama:
#
#   A. Perp-vs-Perp Cointegration StatArb (1H Closed Bars, Zero Look-Ahead):
#      - Pasangan: SOL/ETH, ETH/BTC, AVAX/SOL (tanpa kaki Spot -> kompatibel
#        100% dengan kolateral BYUSDT/USDe di UTA Cross Margin).
#      - Rolling OLS Beta 120 jam (5 hari) & Z-Score spread logaritmik.
#      - Entry hanya di jam kosong (17:00-06:00 UTC hari kerja + akhir pekan)
#        atau khusus akhir pekan, dengan ukuran lot riil sesuai min_qty Bybit.
#   B. 7-Day Weekend Momentum (ACR Journal Weekend Effect):
#      - Entry Jumat 20:00 UTC (atau Sabtu 00:00 UTC) setelah F3 COMBO selesai,
#        tutup Minggu 23:00 UTC (atau Senin 06:00 UTC) sebelum F3 COMBO aktif.
#      - Menguji Long Top-2 (trend filter) vs Market-Neutral Long Top / Short Bot.
#
# Seluruh biaya menggunakan Funding Historis Riil Bybit V5 pada KEDUA kaki
# (Long & Short) serta Stress-Test S2 (Slippage Taker 0.05% + Funding Bayar 2x).
# ==============================================================================

BYBIT_BASE = os.getenv("BYBIT_API_BASE", "https://api.bybit.com").rstrip("/")
RELAY_SECRET = os.getenv("RELAY_SECRET", "").strip()
SCAN_DAYS = int(os.getenv("SCAN_DAYS", "730"))
MC_RUNS = int(os.getenv("MC_RUNS", "2000"))

SYMBOLS = ["BTCUSDT", "ETHUSDT", "SOLUSDT", "XRPUSDT", "DOGEUSDT", "BNBUSDT", "AVAXUSDT"]
P6_SYMBOLS = ["ETHUSDT", "SOLUSDT", "XRPUSDT", "DOGEUSDT", "BNBUSDT", "AVAXUSDT"]

INIT_CAP = 60.0
WD_STEP = 10.0
HYBRID_SCALE_CAP = 3.0
FEE_MAKER = 0.0002
FEE_TAKER = 0.00055
LEVERAGE_CAP = 50
MIN_ORDER_USD = 5.0
LEG_TARGET_USD = 30.0  # Target notional per kaki untuk modal $60 (aman di margin UTA)


def fmt_date(ts_ms):
    return datetime.fromtimestamp(ts_ms / 1000.0, tz=timezone.utc).strftime("%Y-%m-%d")


def round_step_ceil(val, step):
    return val if step <= 0 else math.ceil((val - 1e-12) / step) * step


def _headers():
    h = {"Accept": "application/json", "User-Agent": "ApexF3Layer3Idle730d/1.0"}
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


def fetch_1h_klines(symbol, start_ms, end_ms):
    all_rows = {}
    cur_end = end_ms
    max_pages = int((end_ms - start_ms) / (1000 * 3_600_000)) + 8
    for _ in range(max_pages):
        res = api_get("/v5/market/kline", {
            "category": "linear", "symbol": symbol,
            "interval": "60", "limit": 1000, "end": cur_end,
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
        time.sleep(0.025)
    sorted_items = sorted(rows.items(), key=lambda x: x[0])
    return {"ts": [x[0] for x in sorted_items], "rate": [x[1] for x in sorted_items]}


def calc_real_funding_cost_pct(fund_series, entry_ts_ms, exit_ts_ms, direction):
    """Positif = bayar funding, negatif = terima funding."""
    ts_list = fund_series.get("ts", [])
    rates = fund_series.get("rate", [])
    if not ts_list:
        eight_h = 8 * 3_600_000
        first_s = ((entry_ts_ms // eight_h) + 1) * eight_h
        cnt = 0 if first_s > exit_ts_ms else int((exit_ts_ms - first_s) // eight_h) + 1
        return cnt * 0.0001 if direction == "LONG" else -cnt * 0.0001
    lo = bisect.bisect_right(ts_list, entry_ts_ms)
    hi = bisect.bisect_right(ts_list, exit_ts_ms)
    total = 0.0
    for i in range(lo, hi):
        r = rates[i]
        total += r if direction == "LONG" else -r
    return total


def is_idle_entry_window(ts_ms, weekend_only=False):
    """Di luar jam kerja F3 COMBO (Senin-Jumat 07:00-16:00 UTC)."""
    dt = datetime.fromtimestamp(ts_ms / 1000.0, tz=timezone.utc)
    wd = dt.weekday()  # 0=Mon .. 4=Fri, 5=Sat, 6=Sun
    hr = dt.hour
    if weekend_only:
        return (wd == 4 and hr >= 18) or (wd in (5, 6))
    if wd in (5, 6):
        return True
    return (hr >= 17) or (hr < 6)


def is_pre_f3_cutoff(ts_ms):
    """Senin-Jumat jam 06:00 UTC (tutup sebelum F3 COMBO aktif jam 07:00 UTC)."""
    dt = datetime.fromtimestamp(ts_ms / 1000.0, tz=timezone.utc)
    return (dt.weekday() < 5) and (dt.hour == 6)


def feasible_leg_notional(sym, px, target_usd, specs):
    sp = specs.get(sym, {"min_qty": 0.001, "qty_step": 0.001, "min_notional": MIN_ORDER_USD, "max_lev": 50})
    min_not = max(sp["min_notional"], sp["min_qty"] * px)
    eff_target = max(target_usd, min_not)
    qty = max(sp["min_qty"], round_step_ceil(eff_target / max(px, 1e-9), sp["qty_step"]))
    return qty * px, min(LEVERAGE_CAP, sp["max_lev"])


# ==============================================================================
# ENGINE 3A: PERP-VS-PERP COINTEGRATION STATARB (ZERO LOOK-AHEAD 1H)
# ==============================================================================
def compute_pair_zscore_series(kl_a, kl_b, window=120):
    """
    Selaraskan bar 1H kedua koin, lalu hitung rolling OLS hedge ratio beta & Z-score
    dari spread logaritmik S_t = ln(A_t) - beta_t * ln(B_t) secara Zero Look-Ahead.
    """
    map_b = {t: (o, h, l, c) for t, o, h, l, c in zip(kl_b["t"], kl_b["o"], kl_b["h"], kl_b["l"], kl_b["c"])}
    ts_list, ca, cb, ha, la, hb, lb = [], [], [], [], [], [], []
    for i, t in enumerate(kl_a["t"]):
        if t in map_b and kl_a["c"][i] > 0 and map_b[t][3] > 0:
            ts_list.append(t)
            ca.append(kl_a["c"][i]); ha.append(kl_a["h"][i]); la.append(kl_a["l"][i])
            ob, h_b, l_b, c_b = map_b[t]
            cb.append(c_b); hb.append(h_b); lb.append(l_b)

    n = len(ts_list)
    log_a = [math.log(x) for x in ca]
    log_b = [math.log(x) for x in cb]
    betas = [None] * n
    zscores = [None] * n

    # O(N) rolling sums untuk OLS beta(log_a ~ log_b)
    sb = sa = sbb = sab = 0.0
    for i in range(n):
        sb += log_b[i]; sa += log_a[i]
        sbb += log_b[i] * log_b[i]; sab += log_b[i] * log_a[i]
        if i >= window:
            j = i - window
            sb -= log_b[j]; sa -= log_a[j]
            sbb -= log_b[j] * log_b[j]; sab -= log_b[j] * log_a[j]
        if i >= window - 1:
            mb = sb / window
            ma = sa / window
            vb = (sbb / window) - (mb * mb)
            cov = (sab / window) - (mb * ma)
            beta = (cov / vb) if vb > 1e-10 else 1.0
            beta = max(0.3, min(2.5, beta))
            betas[i] = beta

            # Hitung mean & std spread pada jendela [i-window+1 .. i] menggunakan beta[i]
            # (Zero Look-Ahead: seluruh data berada di <= i)
            s_vals = [log_a[k] - beta * log_b[k] for k in range(i - window + 1, i + 1)]
            mu = sum(s_vals) / window
            var = sum((x - mu) ** 2 for x in s_vals) / window
            sd = math.sqrt(var) if var > 1e-12 else 0.0
            if sd > 1e-8:
                zscores[i] = (s_vals[-1] - mu) / sd

    return {
        "t": ts_list, "ca": ca, "cb": cb, "ha": ha, "la": la, "hb": hb, "lb": lb,
        "beta": betas, "z": zscores,
    }


def extract_statarb_trades(pairs, kl_by_sym, funding_by_sym, start_ms, end_ms,
                           z_entry=2.0, z_exit=0.2, z_stop=3.5, max_hold_h=36,
                           weekend_only=False, force_flat_f3=False, use_maker_entry=True):
    """Ekstrak kandidat trade StatArb kronologis (close bar i -> entry di close bar i / open bar i+1)."""
    all_trades = []
    for sym_a, sym_b in pairs:
        if sym_a not in kl_by_sym or sym_b not in kl_by_sym:
            continue
        ser = compute_pair_zscore_series(kl_by_sym[sym_a], kl_by_sym[sym_b], window=120)
        t, ca, cb, z = ser["t"], ser["ca"], ser["cb"], ser["z"]
        fa = funding_by_sym.get(sym_a, {"ts": [], "rate": []})
        fb = funding_by_sym.get(sym_b, {"ts": [], "rate": []})

        n = len(t)
        i = 125
        while i < n - 2:
            ts = t[i]
            if ts < start_ms or ts > end_ms:
                i += 1
                continue
            zi = z[i]
            if zi is None or not is_idle_entry_window(ts, weekend_only=weekend_only):
                i += 1
                continue

            spread_dir = None
            if zi <= -z_entry:
                spread_dir = "LONG_SPREAD"   # Long A, Short B
            elif zi >= z_entry:
                spread_dir = "SHORT_SPREAD"  # Short A, Long B

            if not spread_dir:
                i += 1
                continue

            # Entry di close bar i (ts_entry = t[i] + 3_600_000)
            entry_ts = ts + 3_600_000
            ea, eb = ca[i], cb[i]
            dir_a = "LONG" if spread_dir == "LONG_SPREAD" else "SHORT"
            dir_b = "SHORT" if spread_dir == "LONG_SPREAD" else "LONG"

            exit_idx = min(n - 1, i + max_hold_h)
            exit_reason = "TIME"
            for j in range(i + 1, min(n, i + max_hold_h + 1)):
                zj = z[j]
                if zj is None:
                    continue
                # Cek SL Z-score dulu (konservatif)
                if (spread_dir == "LONG_SPREAD" and zj <= -z_stop) or (spread_dir == "SHORT_SPREAD" and zj >= z_stop):
                    exit_idx = j
                    exit_reason = "SL_Z"
                    break
                # Cek TP Mean-Reversion
                if (spread_dir == "LONG_SPREAD" and zj >= -z_exit) or (spread_dir == "SHORT_SPREAD" and zj <= z_exit):
                    exit_idx = j
                    exit_reason = "TP_Z"
                    break
                # Opsional: tutup sebelum sesi F3 COMBO 07:00 UTC
                if force_flat_f3 and is_pre_f3_cutoff(t[j] + 3_600_000):
                    exit_idx = j
                    exit_reason = "PRE_F3"
                    break

            exit_ts = t[exit_idx] + 3_600_000
            xa, xb = ca[exit_idx], cb[exit_idx]

            ret_a = ((xa - ea) / ea) if dir_a == "LONG" else ((ea - xa) / ea)
            ret_b = ((xb - eb) / eb) if dir_b == "LONG" else ((eb - xb) / eb)

            fc_a = calc_real_funding_cost_pct(fa, entry_ts, exit_ts, dir_a)
            fc_b = calc_real_funding_cost_pct(fb, entry_ts, exit_ts, dir_b)

            # Fee & taker sides (per kaki)
            en_fee = FEE_MAKER if use_maker_entry else FEE_TAKER
            en_taker = 0.0 if use_maker_entry else 1.0
            ex_fee = FEE_MAKER if (use_maker_entry and exit_reason == "TP_Z") else FEE_TAKER
            ex_taker = 0.0 if (use_maker_entry and exit_reason == "TP_Z") else 1.0

            all_trades.append({
                "kind": "STATARB",
                "pair": f"{sym_a}/{sym_b}",
                "legs": [
                    {"sym": sym_a, "px": ea, "ret": ret_a, "fc": fc_a, "fee_rt": en_fee + ex_fee, "taker_sides": en_taker + ex_taker},
                    {"sym": sym_b, "px": eb, "ret": ret_b, "fc": fc_b, "fee_rt": en_fee + ex_fee, "taker_sides": en_taker + ex_taker},
                ],
                "entry_ts": entry_ts,
                "exit_ts": exit_ts,
                "reason": exit_reason,
            })
            i = exit_idx + 1

    all_trades.sort(key=lambda x: x["entry_ts"])
    return all_trades


# ==============================================================================
# ENGINE 3B: 7-DAY WEEKEND MOMENTUM (ZERO OVERLAP WITH F3 COMBO)
# ==============================================================================
def extract_weekend_momentum_trades(kl_by_sym, funding_by_sym, start_ms, end_ms,
                                    entry_wd=4, entry_hr=20, exit_wd=6, exit_hr=23,
                                    n_long=2, n_short=0, min_ret7d=0.0, sl_pct=0.05):
    """
    Setiap akhir pekan: hitung return 7 hari terakhir (168 jam) pada P6_SYMBOLS,
    masuk di (entry_wd, entry_hr) UTC, keluar di (exit_wd, exit_hr) UTC atau kena SL per kaki.
    """
    # Bangun peta timestamp -> index per koin
    ts_union = set()
    idx_map = {}
    for sym in P6_SYMBOLS:
        kl = kl_by_sym.get(sym)
        if not kl:
            continue
        m = {t: i for i, t in enumerate(kl["t"])}
        idx_map[sym] = m
        ts_union.update(kl["t"])

    sorted_ts = sorted(ts_union)
    trades = []

    for ts in sorted_ts:
        if ts < start_ms or ts > end_ms:
            continue
        dt = datetime.fromtimestamp(ts / 1000.0, tz=timezone.utc)
        if dt.weekday() != entry_wd or dt.hour != entry_hr:
            continue

        # Hitung return 7 hari (168 bar 1H sebelum ts — ketat Zero Look-Ahead!)
        ranked = []
        for sym in P6_SYMBOLS:
            m = idx_map.get(sym, {})
            idx = m.get(ts)
            if idx is None or idx < 168:
                continue
            kl = kl_by_sym[sym]
            c_now = kl["c"][idx]
            c_7d = kl["c"][idx - 168]
            if c_7d > 0:
                ranked.append((sym, (c_now - c_7d) / c_7d, idx))
        if len(ranked) < max(4, n_long + n_short):
            continue

        ranked.sort(key=lambda x: x[1], reverse=True)
        chosen = []
        # Long Top-N
        for sym, r7, idx in ranked[:n_long]:
            if r7 >= min_ret7d:
                chosen.append((sym, "LONG", idx))
        # Short Bottom-N
        if n_short > 0:
            for sym, r7, idx in ranked[-n_short:]:
                chosen.append((sym, "SHORT", idx))
        if not chosen:
            continue

        # Cari durasi hold sampai (exit_wd, exit_hr) UTC (maks 60 jam)
        entry_ts = ts + 3_600_000
        legs = []
        latest_exit_ts = entry_ts

        for sym, direction, s_idx in chosen:
            kl = kl_by_sym[sym]
            fser = funding_by_sym.get(sym, {"ts": [], "rate": []})
            e_px = kl["c"][s_idx]
            is_long = (direction == "LONG")
            sl_px = e_px * (1.0 - sl_pct) if is_long else e_px * (1.0 + sl_pct)

            ex_idx = s_idx
            ex_px = e_px
            hit_sl = False
            for step in range(1, 65):
                j = s_idx + step
                if j >= len(kl["t"]):
                    break
                bar_hi, bar_lo, bar_cl = kl["h"][j], kl["l"][j], kl["c"][j]
                if (bar_lo <= sl_px) if is_long else (bar_hi >= sl_px):
                    ex_idx = j
                    ex_px = sl_px
                    hit_sl = True
                    break
                dt_j = datetime.fromtimestamp((kl["t"][j] + 3_600_000) / 1000.0, tz=timezone.utc)
                ex_idx = j
                ex_px = bar_cl
                if dt_j.weekday() == exit_wd and dt_j.hour == exit_hr:
                    break

            exit_ts = kl["t"][ex_idx] + 3_600_000
            latest_exit_ts = max(latest_exit_ts, exit_ts)
            ret = ((ex_px - e_px) / e_px) if is_long else ((e_px - ex_px) / e_px)
            fc = calc_real_funding_cost_pct(fser, entry_ts, exit_ts, direction)
            legs.append({
                "sym": sym, "px": e_px, "ret": ret, "fc": fc,
                "fee_rt": FEE_TAKER + FEE_TAKER, "taker_sides": 2.0,
            })

        trades.append({
            "kind": "WKND_MOM",
            "pair": f"WKND(L{n_long}/S{n_short})",
            "legs": legs,
            "entry_ts": entry_ts,
            "exit_ts": latest_exit_ts,
            "reason": "WKND",
        })

    trades.sort(key=lambda x: x["entry_ts"])
    return trades


# ==============================================================================
# SIMULATOR PORTOFOLIO ($60 UTA, HYBRID 50/50, REAL LOT SPECS & FUNDING)
# ==============================================================================
def run_portfolio_sim(trades, specs, start_ms, end_ms, max_concurrent=1,
                      leg_target_usd=LEG_TARGET_USD, fund_mult=1.0, slippage_taker=0.0002):
    eq, peak, max_dd = INIT_CAP, INIT_CAP, 0.0
    base_cap = INIT_CAP
    vault = 0.0
    trades_log, ret_fracs = [], []
    active_exits = []
    skipped_margin = 0
    net_funding_usd = 0.0
    worst_trade_pct = 0.0

    for tr in trades:
        ts = tr["entry_ts"]
        if ts < start_ms or ts > end_ms:
            continue
        if eq < 2.0:
            break

        active_exits = [ex for ex in active_exits if ex > ts]
        if len(active_exits) >= max_concurrent:
            continue

        scale = min(HYBRID_SCALE_CAP, max(1.0, base_cap / INIT_CAP))
        legs = tr["legs"]

        # Samakan dollar-notional antar kaki (untuk StatArb / Market-Neutral agar benar-benar netral!)
        min_req_notional = leg_target_usd * scale
        for lg in legs:
            sp = specs.get(lg["sym"], {"min_qty": 0.001, "qty_step": 0.001, "min_notional": MIN_ORDER_USD, "max_lev": 50})
            min_req_notional = max(min_req_notional, sp["min_notional"], sp["min_qty"] * lg["px"])

        total_margin_req = 0.0
        leg_execs = []
        for lg in legs:
            notional, eff_lev = feasible_leg_notional(lg["sym"], lg["px"], min_req_notional, specs)
            total_margin_req += notional / float(eff_lev)
            leg_execs.append((lg, notional))

        # Margin guard ketat agar tidak mengganggu margin F3 COMBO
        if total_margin_req > eq * 0.70:
            skipped_margin += 1
            continue

        raw_pnl = 0.0
        for lg, notional in leg_execs:
            fee_pct = lg["fee_rt"] + (lg["taker_sides"] * slippage_taker)
            raw_fc = lg["fc"]
            eff_fc = (raw_fc * fund_mult) if raw_fc > 0 else raw_fc
            f_usd = notional * eff_fc
            net_funding_usd += f_usd
            raw_pnl += (notional * lg["ret"]) - (notional * fee_pct) - f_usd

        pnl_usd = max(-eq * 0.95, raw_pnl)
        eq_before = max(0.01, eq)
        ret_f = max(-0.95, pnl_usd / eq_before)
        worst_trade_pct = min(worst_trade_pct, ret_f * 100.0)

        eq = max(0.01, eq + pnl_usd)
        ret_fracs.append(ret_f)
        active_exits.append(tr["exit_ts"])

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

    return {
        "tot": tot, "wr": wr, "pf": pf, "max_dd": max_dd,
        "eq": eq, "base_cap": base_cap, "vault": vault, "wealth": wealth, "growth": growth,
        "avg_usd_mo": (wealth - INIT_CAP) / months,
        "wd_per_yr": vault / max(0.5, months / 12.0),
        "ret_fracs": ret_fracs, "worst_trd_pct": worst_trade_pct,
        "skipped_margin": skipped_margin, "net_funding_usd": net_funding_usd,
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


def eval_strategy(label, trades, specs, start_ms, mid_ms, end_ms,
                  max_conc=1, leg_usd=LEG_TARGET_USD, fund_mult=1.0, slip=0.0002):
    day_ms = 86_400_000
    roll_win = 90 if SCAN_DAYS >= 365 else 60
    span_roll = max(1, (end_ms - roll_win * day_ms) - start_ms)

    y1 = run_portfolio_sim(trades, specs, start_ms, mid_ms, max_conc, leg_usd, fund_mult, slip)
    y2 = run_portfolio_sim(trades, specs, mid_ms, end_ms, max_conc, leg_usd, fund_mult, slip)
    r = run_portfolio_sim(trades, specs, start_ms, end_ms, max_conc, leg_usd, fund_mult, slip)

    r_gs, r_dds = [], []
    for k in range(12):
        rs = start_ms + int(span_roll * k / 11.0)
        rr = run_portfolio_sim(trades, specs, rs, min(end_ms, rs + roll_win * day_ms), max_conc, leg_usd, fund_mult, slip)
        r_gs.append(rr["growth"])
        r_dds.append(rr["max_dd"])
    r_pos = sum(1 for g in r_gs if g > 0)
    r_wdd = max(r_dds) if r_dds else 0.0
    mc = run_mc(r["ret_fracs"], MC_RUNS)

    both_pos = (y1["growth"] > 0 and y2["growth"] > 0)
    is_go = both_pos and r["pf"] >= 1.15 and mc["bt_prob"] >= 80.0 and mc["sh_dd50"] < 5.0 and r["max_dd"] <= 35.0
    if is_go:
        verdict = "✅ **GO**"
    elif both_pos and r["pf"] >= 1.08 and mc["sh_dd50"] < 15.0:
        verdict = "⚠️ **BATAS**"
    else:
        verdict = "❌ **NO-GO**"

    row = (
        f"| **{label}** | `{y1['growth']:+.1f}%` / `{y2['growth']:+.1f}%` | "
        f"**`${r['avg_usd_mo']:+.2f}/bln`** (`WD ${r['wd_per_yr']:.0f}/thn`) | "
        f"WD `${r['vault']:.0f}` + Cap `${r['base_cap']:.0f}` → **${r['wealth']:.2f} (`{r['growth']:+.1f}%`)** | "
        f"`{r['tot']}` (`Fund ${r['net_funding_usd']:+.2f}`) | "
        f"**{r['wr']:.1f}%** / PF {r['pf']:.2f} / `-{r['max_dd']:.1f}%` | "
        f"`{r['worst_trd_pct']:+.1f}%` | `{r_pos}/12` / `-{r_wdd:.1f}%` | "
        f"`{mc['bt_prob']:.1f}%` / **`{mc['sh_dd50']:.1f}%`** | {verdict} |"
    )
    return row, r, is_go


def main():
    end_ms = int(time.time() * 1000)
    start_ms = end_ms - SCAN_DAYS * 86_400_000
    warmup_start_ms = start_ms - 14 * 86_400_000
    mid_ms = start_ms + (end_ms - start_ms) // 2

    print(f"🌙 UJI 730 HARI — LAPIS 3 MESIN JAM KOSONG (STATARB + WEEKEND MOMENTUM)...")
    specs = fetch_specs(SYMBOLS)
    kl_by_sym, funding_by_sym = {}, {}
    for idx, sym in enumerate(SYMBOLS, 1):
        print(f"  ⬇️ Fetch 1H Kline & Funding Riil [{idx}/{len(SYMBOLS)}]: {sym}...")
        kl_by_sym[sym] = fetch_1h_klines(sym, warmup_start_ms, end_ms)
        funding_by_sym[sym] = fetch_funding_history(sym, start_ms, end_ms)

    # Susun 10 skenario (6 StatArb + 4 Weekend Momentum)
    scenarios = [
        ("A1. StatArb SOL/ETH (Z 2.0/0.2, SL 3.5, Idle+Wknd)",
         extract_statarb_trades([("SOLUSDT", "ETHUSDT")], kl_by_sym, funding_by_sym, start_ms, end_ms, 2.0, 0.2, 3.5, 36, False, False, True), 1, 30.0),
        ("A2. StatArb SOL/ETH (Z 2.5/0.2, SL 4.0, Idle+Wknd)",
         extract_statarb_trades([("SOLUSDT", "ETHUSDT")], kl_by_sym, funding_by_sym, start_ms, end_ms, 2.5, 0.2, 4.0, 48, False, False, True), 1, 30.0),
        ("A3. StatArb ETH/BTC (Z 2.0/0.2, SL 3.5, Idle+Wknd)",
         extract_statarb_trades([("ETHUSDT", "BTCUSDT")], kl_by_sym, funding_by_sym, start_ms, end_ms, 2.0, 0.2, 3.5, 36, False, False, True), 1, 30.0),
        ("A4. StatArb AVAX/SOL (Z 2.0/0.2, SL 3.5, Idle+Wknd)",
         extract_statarb_trades([("AVAXUSDT", "SOLUSDT")], kl_by_sym, funding_by_sym, start_ms, end_ms, 2.0, 0.2, 3.5, 36, False, False, True), 1, 25.0),
        ("A5. StatArb Multi (SOL/ETH+AVAX/SOL, Z 2.2, PreF3 Flat)",
         extract_statarb_trades([("SOLUSDT", "ETHUSDT"), ("AVAXUSDT", "SOLUSDT")], kl_by_sym, funding_by_sym, start_ms, end_ms, 2.2, 0.2, 3.5, 36, False, True, True), 1, 30.0),
        ("A6. StatArb Multi (SOL/ETH+ETH/BTC+AVAX/SOL, Wknd Only)",
         extract_statarb_trades([("SOLUSDT", "ETHUSDT"), ("ETHUSDT", "BTCUSDT"), ("AVAXUSDT", "SOLUSDT")], kl_by_sym, funding_by_sym, start_ms, end_ms, 2.0, 0.2, 3.5, 48, True, True, True), 1, 30.0),
        ("W1. Wknd Mom Long Top-2 (Fri20->Sun23, Ret7d>0, SL 5%)",
         extract_weekend_momentum_trades(kl_by_sym, funding_by_sym, start_ms, end_ms, 4, 20, 6, 23, 2, 0, 0.0, 0.05), 1, 25.0),
        ("W2. Wknd Mom L2/S2 Market-Neutral (Fri20->Sun23, SL 5%)",
         extract_weekend_momentum_trades(kl_by_sym, funding_by_sym, start_ms, end_ms, 4, 20, 6, 23, 2, 2, -9.0, 0.05), 1, 20.0),
        ("W3. Wknd Mom L1/S1 Market-Neutral (Fri20->Sun23, SL 6%)",
         extract_weekend_momentum_trades(kl_by_sym, funding_by_sym, start_ms, end_ms, 4, 20, 6, 23, 1, 1, -9.0, 0.06), 1, 25.0),
        ("W4. Wknd Mom Long Top-2 (Sat00->Mon06, Ret7d>2%, SL 5%)",
         extract_weekend_momentum_trades(kl_by_sym, funding_by_sym, start_ms, end_ms, 5, 0, 0, 6, 2, 0, 0.02, 0.05), 1, 25.0),
    ]

    hdr = (
        "| Strategi Jam Kosong Lapis 3 (Modal `$60` UTA, Hybrid 50/50) | Thn 1 / Thn 2 | Avg Profit/Bln (`WD/Thn`) | "
        "WD + Modal Kerja → Total Wealth | Trd (`Net Fund`) | WR / PF / MaxDD | Worst Trd | "
        "Roll 12x90H (`Pos / WorstDD`) | MC 2000x (`Prob / DD>=50%`) | Verdict |"
    )
    sep = "| :--- | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :---: |"

    lines = [
        f"## 🌙 UJI {SCAN_DAYS} HARI — LAPIS 3 MESIN JAM KOSONG 73,2% (STATARB PERP-VS-PERP & WEEKEND MOMENTUM)",
        f"- **Rentang Data:** `{fmt_date(start_ms)}` s/d `{fmt_date(end_ms)}` | **Funding:** Historis Riil Bybit V5 pada KEDUA Kaki | **Lot:** Real `min_qty` Bybit",
        "",
        "### 💎 BAGIAN 1: S1 Realistis (Maker Entry/TP StatArb, Taker SL/Wknd + Slip `0.02%`)",
        hdr, sep,
    ]

    s1_results = []
    for lbl, trs, mc_c, l_usd in scenarios:
        row, res, is_go = eval_strategy(lbl, trs, specs, start_ms, mid_ms, end_ms, mc_c, l_usd, 1.0, 0.0002)
        lines.append(row)
        s1_results.append((lbl, trs, mc_c, l_usd, res, is_go))

    # Stress-Test S2 untuk Top-5 berdasarkan Wealth & Verdict
    top5 = sorted(s1_results, key=lambda x: (1 if x[5] else 0, x[4]["wealth"] - x[4]["max_dd"]), reverse=True)[:5]
    lines.extend([
        "",
        "### 🔥 BAGIAN 2: Stress-Test S2 (Funding Bayar 2× + Slip Taker `0.05%`) — Top-5 Kandidat",
        hdr, sep,
    ])
    for lbl, trs, mc_c, l_usd, _, _ in top5:
        row_s2, _, _ = eval_strategy(f"[S2] {lbl}", trs, specs, start_ms, mid_ms, end_ms, mc_c, l_usd, 2.0, 0.0005)
        lines.append(row_s2)

    # BAGIAN 3: Audit Lot Minimum Riil Bybit untuk Modal $60
    lines.extend([
        "",
        "### 📊 BAGIAN 3: Audit Kelayakan Lot Minimum Riil Bybit pada Modal `$60`",
        "| Koin | Harga Terakhir | `minOrderQty` | Min Notional Riil (`USD`) | Max Leverage | Estimasi Margin Min (`USD`) |",
        "| :--- | :---: | :---: | :---: | :---: | :---: |",
    ])
    for sym in SYMBOLS:
        sp = specs.get(sym, {"min_qty": 0.0, "min_notional": 5.0, "max_lev": 50})
        last_px = kl_by_sym[sym]["c"][-1] if kl_by_sym.get(sym, {}).get("c") else 0.0
        min_not = max(sp["min_notional"], sp["min_qty"] * last_px)
        eff_lev = min(LEVERAGE_CAP, sp["max_lev"])
        min_mgn = min_not / float(eff_lev) if eff_lev > 0 else min_not
        lines.append(
            f"| **{sym}** | `${last_px:,.2f}` | `{sp['min_qty']}` | `${min_not:.2f}` | `{eff_lev}x` | `${min_mgn:.2f}` |"
        )

    report = "\n".join(lines)
    print("\n" + report)
    summary_path = os.getenv("GITHUB_STEP_SUMMARY", "").strip()
    if summary_path:
        with open(summary_path, "a", encoding="utf-8") as f:
            f.write(report + "\n")


if __name__ == "__main__":
    main()
