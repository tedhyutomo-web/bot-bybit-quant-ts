import os
import time
import math
import json
import random
import urllib.parse
import urllib.request
from datetime import datetime, timezone

# ==============================================================================
# BACKTEST AUTO-SCANNER P4v2 (FUNDING SETTLEMENT 5m) — TOP 80 KOIN BYBIT
# ==============================================================================
# Arsitektur 2-Tahap Ultra-Cepat (Anti Rate-Limit):
#   Tahap 1: Ambil Top 80 koin Linear USDT paling likuid (Turnover 24H >= $5M)
#            lalu scan riwayat Funding Rate 180 Hari (~6 Bulan).
#   Tahap 2: Hanya fetch jendela candle 5m (50 bar) tepat di sekitar momen
#            Funding Ekstrem (00:00 / 08:00 / 16:00 UTC) untuk simulasi presisi.
#
# 3 Tier Ambang Funding yang Diadu (Modal $100 | Lev 5x | Risk 4% | Max 5 Slot):
#   S1. Moderat       : Funding >= +0.035% (SHORT) / <= -0.020% (LONG)
#   S2. Ekstrem       : Funding >= +0.050% (SHORT) / <= -0.035% (LONG)
#   S3. Super Ekstrem : Funding >= +0.080% (SHORT) / <= -0.050% (LONG)
#
# 4 Metode Validasi Penuh (180 Hari):
#   1. OOS vs IS      : Paruh 1 OOS (90H) vs Paruh 2 IS (90H) vs Full 180H
#   2. Walk-Forward   : Per 30 Hari (6 Bulan)
#   3. Rolling 12x    : 12 Titik Start x 60 Hari (Pos / Med / WorstDD)
#   4. Monte Carlo    : 2.000x (Order Shuffle + Bootstrap + P5 + DD>=50%)
# ==============================================================================

BYBIT_BASE = os.getenv("BYBIT_API_BASE", "https://api.bybit.com").rstrip("/")
RELAY_SECRET = os.getenv("RELAY_SECRET", "").strip()
SCAN_DAYS = int(os.getenv("SCAN_DAYS", "180"))
SCAN_TOP_N = int(os.getenv("SCAN_TOP_N", "80"))
MC_RUNS = int(os.getenv("MC_RUNS", "2000"))

INIT_CAP = 100.00
RISK_PCT = 0.04
LEVERAGE = 5
MAX_SLOTS_100 = 5
MIN_ORDER_USD = 5.0
FEE_MAKER_PCT = 0.0004   # 0.04% round-trip (TP PostOnly)
FEE_TAKER_PCT = 0.0011   # 0.11% round-trip (SL / Time-Stop)

TIERS = [
    {"id": "S1", "label": "S1. Moderat (+0.035% / -0.020%)",       "hi": 0.00035, "lo": -0.00020},
    {"id": "S2", "label": "S2. Ekstrem (+0.050% / -0.035%)",       "hi": 0.00050, "lo": -0.00035},
    {"id": "S3", "label": "S3. Super Ekstrem (+0.080% / -0.050%)", "hi": 0.00080, "lo": -0.00050},
]

EXCLUDE_SYMS = {"USDCUSDT", "USDEUSDT", "FDUSDUSDT", "DAIUSDT", "TUSDUSDT", "PYUSDUSDT"}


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
    h = {"Accept": "application/json", "User-Agent": "ApexP4v2Scanner/1.0"}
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


def fetch_top_liquid_coins(top_n=80, min_turnover=5_000_000.0):
    res = api_get("/v5/market/tickers", {"category": "linear"})
    rows = []
    for it in res.get("list", []):
        sym = it.get("symbol", "")
        if (not sym.endswith("USDT")) or (sym in EXCLUDE_SYMS):
            continue
        t24 = float(it.get("turnover24h", 0.0) or 0.0)
        if t24 >= min_turnover:
            rows.append((t24, sym))
    rows.sort(key=lambda x: -x[0])
    return [s for _, s in rows[:top_n]]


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
                "max_lev": int(float(lev.get("maxLeverage", 25) or 25)),
            }
    return specs


def fetch_funding_history(symbol, start_ms, end_ms):
    all_f = {}
    cur_end = end_ms
    for _ in range(8):
        res = api_get("/v5/market/funding/history", {
            "category": "linear", "symbol": symbol,
            "limit": 200, "endTime": cur_end
        })
        raw = res.get("list", [])
        if not raw:
            break
        oldest_ts = None
        for r in raw:
            ts = int(r["fundingRateTimestamp"])
            if ts >= start_ms:
                all_f[ts] = float(r["fundingRate"])
            if oldest_ts is None or ts < oldest_ts:
                oldest_ts = ts
        if oldest_ts is None or oldest_ts <= start_ms:
            break
        cur_end = oldest_ts - 1
        time.sleep(0.02)
    return sorted(all_f.items())


def fetch_5m_window(symbol, settle_ts_ms):
    """Fetch 50 candle 5m di sekitar waktu settlement (30 bar sebelum + 20 bar sesudah)."""
    end_ms = settle_ts_ms + 20 * 300_000
    res = api_get("/v5/market/kline", {
        "category": "linear", "symbol": symbol,
        "interval": "5", "limit": 50, "end": end_ms
    })
    raw = res.get("list", [])
    if len(raw) < 25:
        return None
    rows = sorted([(int(r[0]), float(r[1]), float(r[2]), float(r[3]), float(r[4])) for r in raw], key=lambda x: x[0])
    return {
        "t": [x[0] for x in rows], "o": [x[1] for x in rows],
        "h": [x[2] for x in rows], "l": [x[3] for x in rows], "c": [x[4] for x in rows],
    }


def calc_atr14_at(h, l, c, idx):
    if idx < 14:
        return None
    trs = []
    for k in range(idx - 13, idx + 1):
        trs.append(max(h[k] - l[k], abs(h[k] - c[k - 1]), abs(l[k] - c[k - 1])))
    return sum(trs) / 14.0


def evaluate_event_outcome(kl, settle_ts_ms, direction):
    """
    Evaluasi 1 event settlement secara Zero Look-Ahead:
      - Candle konfirmasi = candle 5m tepat di `settle_ts_ms` (misal 00:00–00:05).
      - Entry = Open candle berikutnya (`settle_ts_ms + 5m`, misal 00:05).
      - TP = 1.2 ATR (min 0.4%), SL = 1.5 ATR (min 0.5%), Max Hold = 18 bar (90 menit).
    """
    t, o, h, l, c = kl["t"], kl["o"], kl["h"], kl["l"], kl["c"]
    try:
        p = t.index(settle_ts_ms)
    except ValueError:
        return None
    i_entry = p + 1
    if i_entry >= len(t) or p < 15:
        return None

    # Cek konfirmasi candle 5m pertama berbalik arah
    if direction == "SHORT" and not (c[p] < o[p]):
        return None
    if direction == "LONG" and not (c[p] > o[p]):
        return None

    atr = calc_atr14_at(h, l, c, p)
    if atr is None or atr <= 1e-12:
        return None

    entry = o[i_entry]
    sl_dist = max(1.5 * atr, entry * 0.005)
    tp_dist = max(1.2 * atr, entry * 0.004)
    is_long = direction == "LONG"
    sl_px = (entry - sl_dist) if is_long else (entry + sl_dist)
    tp_px = (entry + tp_dist) if is_long else (entry - tp_dist)

    exit_px, fee_use = None, FEE_TAKER_PCT
    max_end = min(len(t), i_entry + 18)
    for k in range(i_entry, max_end):
        hit_sl = (l[k] <= sl_px) if is_long else (h[k] >= sl_px)
        hit_tp = (not hit_sl) and ((h[k] >= tp_px) if is_long else (l[k] <= tp_px))
        if hit_sl:
            exit_px, fee_use = sl_px, FEE_TAKER_PCT
            break
        if hit_tp:
            exit_px, fee_use = tp_px, FEE_MAKER_PCT
            break
    if exit_px is None:
        exit_px, fee_use = c[max_end - 1], FEE_TAKER_PCT

    pnl_pct = ((exit_px - entry) / entry) if is_long else ((entry - exit_px) / entry)
    return {
        "entry": entry, "sl_dist": sl_dist, "pnl_pct": pnl_pct, "fee": fee_use,
    }


def run_sim_events(events_by_ts, specs, start_ms, end_ms, hi_thr, lo_thr):
    eq, peak, max_dd = INIT_CAP, INIT_CAP, 0.0
    max_sl, cur_sl = 0, 0
    trades_log, ret_fracs = [], []

    for ts in sorted(events_by_ts.keys()):
        if ts < start_ms or ts > end_ms:
            continue
        if eq < 2.0:
            break

        # Filter event sesuai ambang tier & urutkan dari funding paling ekstrem
        cands = []
        for ev in events_by_ts[ts]:
            fr = ev["fr"]
            if (ev["dir"] == "SHORT" and fr >= hi_thr) or (ev["dir"] == "LONG" and fr <= lo_thr):
                cands.append(ev)
        if not cands:
            continue
        cands.sort(key=lambda x: -abs(x["fr"]))

        base_slots = MAX_SLOTS_100 if eq >= 75.0 else (4 if eq >= 50.0 else (3 if eq >= 30.0 else 2))
        dd_now = (peak - eq) / peak if peak > 0 else 0.0
        risk_mult, allow_slots = 1.0, base_slots
        if dd_now >= 0.20:
            risk_mult, allow_slots = 0.35, 1
        elif dd_now >= 0.15:
            risk_mult, allow_slots = 0.50, min(base_slots, 2)
        elif dd_now >= 0.10:
            risk_mult = 0.70

        eq_snap = eq
        for ev in cands[:allow_slots]:
            sym = ev["sym"]
            sp = specs.get(sym, {"min_qty": 0.0, "min_notional": MIN_ORDER_USD, "max_lev": 25})
            eff_lev = min(LEVERAGE, sp["max_lev"])
            max_not = (eq_snap / float(base_slots)) * 0.95 * float(eff_lev)
            coin_min = max(sp["min_notional"], sp["min_qty"] * ev["entry"])
            if max_not < coin_min:
                continue
            notional = max(coin_min, min((eq_snap * RISK_PCT * risk_mult) / max(ev["sl_dist"] / ev["entry"], 0.003), max_not))
            used_margin = notional / float(eff_lev)
            pnl_usd = max(-used_margin, (notional * ev["pnl_pct"]) - (notional * ev["fee"]))

            eq_before = max(0.01, eq)
            eq = max(0.01, eq + pnl_usd)
            peak = max(peak, eq)
            max_dd = max(max_dd, (peak - eq) / peak * 100.0)
            ret_fracs.append(max(-0.95, pnl_usd / eq_before))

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
    growth = (eq - INIT_CAP) / INIT_CAP * 100.0
    weeks_span = max(1.0 / 7.0, (end_ms - start_ms) / (7.0 * 86_400_000.0))

    return {
        "tot": tot, "trd_wk": tot / weeks_span, "wr": wr, "pf": pf,
        "avg_pnl": (sum(trades_log) / tot) if tot > 0 else 0.0,
        "avg_w": (gw / len(wins)) if wins else 0.0,
        "avg_l": (gl / len(losses)) if losses else 0.0,
        "max_sl": max_sl, "max_dd": max_dd, "eq": eq, "growth": growth, "ret_fracs": ret_fracs,
    }


def run_mc_full(ret_fracs, n_runs=2000, seed=42):
    if not ret_fracs:
        return {"sh_dd95": 0.0, "sh_dd50": 0.0, "bt_prob": 0.0, "bt_p5": 0.0, "bt_med": 0.0}
    rng = random.Random(seed)
    n = len(ret_fracs)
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

    k_half = max(1, n // 2)
    bt_gs = []
    for _ in range(n_runs):
        seq = rng.choices(ret_fracs, k=k_half)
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


def main():
    end_ms = int(time.time() * 1000)
    start_ms = end_ms - SCAN_DAYS * 86_400_000
    print(f"🔎 AUTO-SCANNER P4v2 (TOP {SCAN_TOP_N} KOIN BYBIT • {SCAN_DAYS} HARI • MODAL ${INIT_CAP:.2f})...")

    coins = fetch_top_liquid_coins(top_n=SCAN_TOP_N, min_turnover=5_000_000.0)
    print(f"  ✅ Ditemukan {len(coins)} koin likuid (Turnover 24H >= $5M).")
    specs = fetch_specs(coins)

    # Tahap 1: Scan riwayat Funding Rate seluruh Top N koin
    raw_events = []
    min_hi = min(t["hi"] for t in TIERS)
    max_lo = max(t["lo"] for t in TIERS)

    for idx, sym in enumerate(coins, 1):
        if idx % 20 == 0 or idx == len(coins):
            print(f"  📡 Scan Funding History [{idx}/{len(coins)}]...")
        fhist = fetch_funding_history(sym, start_ms, end_ms)
        for ts, fr in fhist:
            dt_u = datetime.fromtimestamp(ts / 1000.0, tz=timezone.utc)
            if dt_u.hour not in (0, 8, 16) or dt_u.minute != 0:
                continue
            if fr >= min_hi:
                raw_events.append((ts, sym, fr, "SHORT"))
            elif fr <= max_lo:
                raw_events.append((ts, sym, fr, "LONG"))

    print(f"  🎯 Total momen Funding Ekstrem ditemukan: {len(raw_events)} event. Mengambil jendela 5m...")

    # Tahap 2: Fetch jendela 5m (50 bar) hanya untuk momen yang terdeteksi
    events_by_ts = {}
    for idx, (ts, sym, fr, direction) in enumerate(raw_events, 1):
        if idx % 50 == 0 or idx == len(raw_events):
            print(f"  ⬇️ Evaluasi 5m Window [{idx}/{len(raw_events)}]...")
        kl = fetch_5m_window(sym, ts)
        if not kl:
            continue
        out = evaluate_event_outcome(kl, ts, direction)
        if out:
            out.update({"sym": sym, "fr": fr, "dir": direction})
            events_by_ts.setdefault(ts, []).append(out)
        time.sleep(0.02)

    day_ms = 86_400_000
    mid_ms = start_ms + (end_ms - start_ms) // 2

    lines = [
        f"## 🔎 HASIL BACKTEST AUTO-SCANNER P4v2 (TOP {len(coins)} KOIN BYBIT • {SCAN_DAYS} HARI)",
        f"- **Rentang Data:** `{fmt_date(start_ms)}` s/d `{fmt_date(end_ms)}` (`{SCAN_DAYS}` Hari) | **Modal Awal:** `${INIT_CAP:.2f}` | **Lev:** `{LEVERAGE}x` | **Risk:** `4%` | **Max Slot:** `{MAX_SLOTS_100}`",
        f"- **Total Event Terdeteksi:** `{len(raw_events)}` momen funding ekstrem across `{len(coins)}` koin likuid.",
        "",
        "| Tier Ambang Funding (5m) | Paruh 1 OOS | Paruh 2 IS | Full (Saldo / Growth) | Trd (Trd/Mgg) | Avg PnL/Trd (W / L) | WR / PF / MaxSL / DD | WF 30H | Roll 12x60H (Pos / Med / WorstDD) | MC 2000x (Prob / P5 / Med / DD95 / DD>=50%) |",
        "| :--- | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :---: |",
    ]

    for tr in TIERS:
        hi, lo = tr["hi"], tr["lo"]
        r1 = run_sim_events(events_by_ts, specs, start_ms, mid_ms, hi, lo)
        r2 = run_sim_events(events_by_ts, specs, mid_ms, end_ms, hi, lo)
        rf = run_sim_events(events_by_ts, specs, start_ms, end_ms, hi, lo)

        n_m = max(1, int((end_ms - start_ms) // (30 * day_ms)))
        wf_pos = 0
        for m in range(n_m):
            qs = start_ms + m * 30 * day_ms
            qe = min(end_ms, qs + 30 * day_ms)
            if run_sim_events(events_by_ts, specs, qs, qe, hi, lo)["growth"] > 0:
                wf_pos += 1

        span_roll = max(1, (end_ms - 60 * day_ms) - start_ms)
        r_gs, r_dds = [], []
        for k in range(12):
            rs = start_ms + int(span_roll * k / 11.0)
            re = min(end_ms, rs + 60 * day_ms)
            rr = run_sim_events(events_by_ts, specs, rs, re, hi, lo)
            r_gs.append(rr["growth"])
            r_dds.append(rr["max_dd"])
        r_gs.sort()
        r_pos = sum(1 for g in r_gs if g > 0)
        r_med = percentile(r_gs, 50)
        r_wdd = max(r_dds) if r_dds else 0.0

        mc = run_mc_full(rf["ret_fracs"], n_runs=MC_RUNS)
        lines.append(
            f"| **{tr['label']}** | `{r1['growth']:+.1f}%` | `{r2['growth']:+.1f}%` | "
            f"**${rf['eq']:.2f} ({rf['growth']:+.1f}%)** | "
            f"{rf['tot']} (`{rf['trd_wk']:.2f}/mgg`) | "
            f"**`${rf['avg_pnl']:+.2f}`** (`+${rf['avg_w']:.2f} / -${rf['avg_l']:.2f}`) | "
            f"**{rf['wr']:.1f}%** / PF {rf['pf']:.2f} / {rf['max_sl']}x / -{rf['max_dd']:.1f}% | "
            f"`{wf_pos}/{n_m}` | `{r_pos}/12` / `{r_med:+.1f}%` / `-{r_wdd:.1f}%` | "
            f"`{mc['bt_prob']:.1f}%` / `{mc['bt_p5']:+.1f}%` / `{mc['bt_med']:+.1f}%` / `-{mc['sh_dd95']:.1f}%` / `{mc['sh_dd50']:.1f}%` |"
        )

    report = "\n".join(lines)
    print("\n" + report)
    summary_path = os.getenv("GITHUB_STEP_SUMMARY", "").strip()
    if summary_path:
        with open(summary_path, "a", encoding="utf-8") as f:
            f.write(report + "\n")


if __name__ == "__main__":
    main()
