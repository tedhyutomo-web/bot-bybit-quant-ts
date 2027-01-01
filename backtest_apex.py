import os
import sys
import time
import math
import json
import heapq
import bisect
import random
import urllib.parse
import urllib.request
from datetime import datetime, timezone
from concurrent.futures import ThreadPoolExecutor, as_completed

# ==============================================================================
# UJI 1-MENIT 730 HARI — TURBIN SAUDAGAR T2-BASE (KRONOLOGIS MURNI exit_ts <= ts)
# ==============================================================================
# Arsitektur 2-Tahap Presisi 1-Menit + Antrean Event Kronologis Murni (heapq):
#   - Strategi Juara : Turbin Konveksitas Kinetik T2-Base (Top 10 Koin Likuid)
#       * Entry : Close 1H menembus amplop High/Low 168H dengan dominasi close
#                 >= 85% (Zero-Rejection Kinetic Impulse, Long & Short simetris).
#       * Exit  : Ratchet Trailing Stop 3.0x ATR24 (verifikasi 1-menit eksak).
#       * Risiko: Leverage 2.5x, Risk 2.5%/trade, Max 5 Slot, Homeostasis PID
#                 (Inverse-Volatility + Drawdown Dampener berbasis TWRR DD).
#   - Audit Kronologis Murni (100% `exit_ts <= ts`, Zero Equity Look-Ahead):
#       * Saat entry di `ts`: hanya mengunci slot, simbol, dan `used_margin`.
#         TIDAK ada PnL yang dicatat di `entry_ts`.
#       * Sebelum entry baru di `ts`: seluruh posisi terbuka dengan `exit_ts <= ts`
#         diselesaikan berurutan via min-heap tepat di `exit_ts` (update `eq`,
#         `TWRR MaxDD`, `Worst Day`, `WD_STEP` sweep, dan `used_margin`).
#   - Sumber Data    : DATA_SOURCE=auto (prioritas Bybit v5 via BYBIT_API_BASE +
#                      RELAY_SECRET lengkap dengan Funding Riil & Lot Specs Bybit;
#                      auto-fallback ke OKX v5 SWAP jika IP terkena geo-block 403).
#
# Matriks 8 Skenario Pertumbuhan Modal (Modal Awal $60 | Kurs Rp 18.495/USD):
#   - BAGIAN 1: S1 Realistis (Funding Riil Bybit + Slippage Taker 0.015%/sisi)
#   - BAGIAN 2: S2 Stress-Test Ekstrem (Funding Bayar 2x + Slippage 3x 0.045%)
#   - BAGIAN 3: Evolusi Penghasilan Sampingan Bulanan (USD & Rupiah)
# ==============================================================================

BYBIT_BASE = os.getenv("BYBIT_API_BASE", "https://api.bybit.com").rstrip("/")
OKX_BASE = os.getenv("OKX_API_BASE", "https://www.okx.com").rstrip("/")
RELAY_SECRET = os.getenv("RELAY_SECRET", "").strip()
DATA_SOURCE = os.getenv("DATA_SOURCE", "auto").strip().lower()
CACHE_DIR = os.getenv("TURBIN_CACHE_DIR", "/tmp/turbin_saudagar_cache").strip()

SCAN_DAYS = int(os.getenv("SCAN_DAYS", "730"))
MC_RUNS = int(os.getenv("MC_RUNS", "2000"))
MAX_WORKERS = int(os.getenv("MAX_WORKERS", "6"))

# Kurs live USD/IDR (default Rp 18.495/USD)
USD_IDR = float(os.getenv("USD_IDR", "18495"))
TOPUP_500K_USD = 500_000.0 / USD_IDR      # ~$27.03
TOPUP_1M_USD = 1_000_000.0 / USD_IDR      # ~$54.07

INIT_CAP = float(os.getenv("INIT_CAP", "60.0"))
WD_STEP = float(os.getenv("WD_STEP", "10.0"))
MAX_SLOTS = int(os.getenv("MAX_SLOTS", "5"))
MAX_SAME_DIR = int(os.getenv("MAX_SAME_DIR", "3"))
BASE_RISK_PCT = float(os.getenv("RISK_PCT", "0.0175"))
LEVERAGE_T2 = float(os.getenv("LEVERAGE", "8.0"))
HM_PCT = float(os.getenv("HM_PCT", "0.03"))         # House-Money Convexity (+3% dari profit cushion di atas setor)
RISK_CAP_PCT = float(os.getenv("RISK_CAP_PCT", "0.0225"))  # Plafon Kelly-Cap pra-XS (2.25%) cegah volatility drag
XS_BOOST = float(os.getenv("XS_BOOST", "1.35"))     # Cross-Sectional Leader/Laggard boost (Top-4 LONG / Bot-4 SHORT)
XS_DIM = float(os.getenv("XS_DIM", "0.75"))         # Cross-Sectional non-leader sizing
MIN_ORDER_USD = 5.0

FEE_TAKER_SIDE = 0.00055   # 0.055% per sisi taker Bybit/OKX
SLIP_S1_SIDE = 0.00015     # 0.015% slippage realistis per sisi
SLIP_S2_SIDE = 0.00045     # 0.045% slippage ekstrem (3x) per sisi
FUND_EST_8H = 0.0001       # Estimasi konservatif jika riwayat funding tidak tersedia

DEFAULT_COINS = [
    "BTCUSDT", "ETHUSDT", "SOLUSDT", "XRPUSDT", "DOGEUSDT",
    "BNBUSDT", "AVAXUSDT", "LINKUSDT", "ADAUSDT", "SUIUSDT",
]
COINS_ENV = os.getenv("SCAN_COINS", "").strip()
SCAN_COINS = [c.strip().upper() for c in COINS_ENV.split(",") if c.strip()] if COINS_ENV else DEFAULT_COINS

# Parameter Final T2-Saudagar-V4 (Kronologis Murni)
LB_HOURS = 168
CSTR_MIN = 0.85
TRAIL_ATR = 3.0
TRAIL_MID_ATR = 2.2   # Progressive Ratchet saat profit >= 4x ATR
TRAIL_TIGHT_ATR = 1.8 # Progressive Ratchet saat profit >= 8x ATR
PYR_TRIG_ATR = 3.0    # Tambah Unit 2 hanya saat profit >= 3x ATR & Unit 1 sudah BE
PYR_ADD_MULT = 0.75   # Ukuran Unit 2 (+75% dari Unit 1)
CI24_MAX = float(os.getenv("CI24_MAX", "55.0"))  # Anti-chop Choppiness Index 24H <= 55

SCENARIOS = [
    ("C0. Baseline $60 Tetap (100% WD · No Top-Up)", 0.0, 0.0, 1.0),
    ("C1. Skenario 1A: Hybrid 50/50 (Cap 3x · No Top-Up)", 0.5, 0.0, 3.0),
    ("C2. Skenario 1B: Hybrid 50/50 (No Cap · No Top-Up)", 0.5, 0.0, None),
    ("C3. Skenario 2A: 100% WD + Top-Up Rp 500rb/bln", 0.0, TOPUP_500K_USD, None),
    ("C4. Skenario 2B: 100% WD + Top-Up Rp 1jt/bln", 0.0, TOPUP_1M_USD, None),
    ("C5. Skenario 2C: 100% WD + Top-Up Rp 1jt (Cap 10x)", 0.0, TOPUP_1M_USD, 10.0),
    ("C6. Bonus Combo A: Hybrid 50/50 + Top-Up Rp 500rb", 0.5, TOPUP_500K_USD, None),
    ("C7. Bonus Combo B: Hybrid 50/50 + Top-Up Rp 1jt", 0.5, TOPUP_1M_USD, None),
    ("C8. Mode Saudagar: Compound Thn 1 → Gaji 100% Thn 2 (+Rp 1jt)", -1.0, TOPUP_1M_USD, None),
    ("C9. Mode Sultan: 100% Compound Penuh 2 Thn (+Rp 1jt/bln)", 1.0, TOPUP_1M_USD, None),
]

UA = "Mozilla/5.0 (compatible; Google-Agent; +https://developers.google.com/crawling/docs/crawlers-fetchers/google-agent)"


def fmt_date(ts_ms):
    return datetime.fromtimestamp(ts_ms / 1000.0, tz=timezone.utc).strftime("%Y-%m-%d")


def fmt_ym(ts_ms):
    return datetime.fromtimestamp(ts_ms / 1000.0, tz=timezone.utc).strftime("%Y-%m")


def fmt_rp(usd_val):
    rp = usd_val * USD_IDR
    sign = "-" if rp < 0 else ""
    a = abs(rp)
    if a >= 1_000_000:
        return f"{sign}Rp{a / 1_000_000:.2f}jt"
    return f"{sign}Rp{a / 1_000:.0f}rb"


def round_step_floor(val, step):
    return val if step <= 0 else math.floor((val + 1e-12) / step) * step


def http_get_json(url, extra_headers=None, timeout=25):
    headers = {"Accept": "application/json", "User-Agent": UA}
    if extra_headers:
        headers.update(extra_headers)
    for attempt in range(4):
        req = urllib.request.Request(url, headers=headers, method="GET")
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                return json.loads(resp.read().decode())
        except Exception:
            if attempt == 3:
                return None
            time.sleep(0.4 * (attempt + 1))
    return None


def bybit_headers():
    return {"x-relay-secret": RELAY_SECRET} if RELAY_SECRET else None


def detect_data_source():
    if DATA_SOURCE in ("bybit", "okx"):
        return DATA_SOURCE
    j = http_get_json(
        f"{BYBIT_BASE}/v5/market/kline?category=linear&symbol=BTCUSDT&interval=60&limit=2",
        extra_headers=bybit_headers(),
        timeout=8,
    )
    if j and j.get("retCode") == 0 and j.get("result", {}).get("list"):
        return "bybit"
    return "okx"


def fetch_bybit_specs(symbols):
    j = http_get_json(
        f"{BYBIT_BASE}/v5/market/instruments-info?category=linear&limit=1000",
        extra_headers=bybit_headers(),
    )
    specs = {}
    sym_set = set(symbols)
    for item in (j or {}).get("result", {}).get("list", []):
        sym = item.get("symbol")
        if sym in sym_set:
            lot = item.get("lotSizeFilter", {})
            lev = item.get("leverageFilter", {})
            specs[sym] = {
                "min_qty": float(lot.get("minOrderQty", 0.001) or 0.001),
                "qty_step": float(lot.get("qtyStep", 0.001) or 0.001),
                "min_notional": float(lot.get("minNotionalValue", MIN_ORDER_USD) or MIN_ORDER_USD),
                "max_lev": int(float(lev.get("maxLeverage", 25) or 25)),
            }
    return specs


def fetch_bybit_funding(symbol, start_ms, end_ms):
    rows = {}
    cur_end = end_ms
    max_pages = int((end_ms - start_ms) / (200 * 8 * 3_600_000)) + 15
    for _ in range(max_pages):
        qs = urllib.parse.urlencode({
            "category": "linear", "symbol": symbol,
            "limit": 200, "endTime": cur_end,
        })
        j = http_get_json(f"{BYBIT_BASE}/v5/market/funding/history?{qs}", extra_headers=bybit_headers())
        raw = (j or {}).get("result", {}).get("list", [])
        if not raw:
            break
        oldest = None
        for r in raw:
            ts = int(r["fundingRateTimestamp"])
            if ts >= start_ms - 86_400_000:
                rows[ts] = float(r["fundingRate"])
            if oldest is None or ts < oldest:
                oldest = ts
        if oldest is None or oldest <= start_ms - 86_400_000:
            break
        cur_end = oldest - 1
        time.sleep(0.025)
    items = sorted(rows.items(), key=lambda x: x[0])
    return {"ts": [x[0] for x in items], "rate": [x[1] for x in items]}


def calc_real_funding_cost_pct(fund_series, entry_ts_ms, exit_ts_ms, direction):
    ts_list = fund_series.get("ts", [])
    rates = fund_series.get("rate", [])
    if not ts_list:
        hold_hours = max(0.0, (exit_ts_ms - entry_ts_ms) / 3_600_000.0)
        return FUND_EST_8H * int(hold_hours // 8)
    lo = bisect.bisect_right(ts_list, entry_ts_ms)
    hi = bisect.bisect_right(ts_list, exit_ts_ms)
    total_rate = 0.0
    for i in range(lo, hi):
        r = rates[i]
        total_rate += r if direction == "LONG" else -r
    return total_rate


def fetch_1h_bybit(symbol, start_ms, end_ms):
    all_rows = {}
    cur_end = end_ms
    max_reqs = int((end_ms - start_ms) / (3_600_000 * 950)) + 5
    for _ in range(max_reqs):
        qs = urllib.parse.urlencode({
            "category": "linear", "symbol": symbol,
            "interval": "60", "limit": 1000, "end": cur_end,
        })
        j = http_get_json(f"{BYBIT_BASE}/v5/market/kline?{qs}", extra_headers=bybit_headers())
        raw = (j or {}).get("result", {}).get("list", [])
        if not raw:
            break
        oldest = None
        for r in raw:
            ts = int(r[0])
            if start_ms <= ts <= end_ms:
                all_rows[ts] = (ts, float(r[1]), float(r[2]), float(r[3]), float(r[4]), float(r[5]))
            if oldest is None or ts < oldest:
                oldest = ts
        if oldest is None or oldest <= start_ms:
            break
        cur_end = oldest - 1
        time.sleep(0.025)
    return sorted(all_rows.values(), key=lambda x: x[0])


def fetch_1h_okx(symbol, start_ms, end_ms):
    base_coin = symbol[:-4] if symbol.endswith("USDT") else symbol
    inst_id = f"{base_coin}-USDT-SWAP"
    all_rows = {}
    cur_after = end_ms + 3_600_000
    max_reqs = int((end_ms - start_ms) / (3_600_000 * 280)) + 8
    for _ in range(max_reqs):
        qs = urllib.parse.urlencode({
            "instId": inst_id, "bar": "1H", "limit": 300, "after": cur_after,
        })
        j = http_get_json(f"{OKX_BASE}/api/v5/market/history-candles?{qs}")
        raw = (j or {}).get("data", [])
        if not raw:
            break
        oldest = None
        for r in raw:
            ts = int(r[0])
            if start_ms <= ts <= end_ms:
                all_rows[ts] = (ts, float(r[1]), float(r[2]), float(r[3]), float(r[4]), float(r[7]))
            if oldest is None or ts < oldest:
                oldest = ts
        if oldest is None or oldest <= start_ms:
            break
        cur_after = oldest
        time.sleep(0.03)
    return sorted(all_rows.values(), key=lambda x: x[0])


def load_1h_coin(symbol, source, start_ms, end_ms):
    os.makedirs(CACHE_DIR, exist_ok=True)
    day_tag = f"{fmt_date(start_ms)}_{fmt_date(end_ms)}"
    cache_path = os.path.join(CACHE_DIR, f"{source}_{symbol}_1h_{day_tag}.json")
    if os.path.exists(cache_path):
        try:
            rows = json.load(open(cache_path, "r", encoding="utf-8"))
            if len(rows) > 500:
                return symbol, rows
        except Exception:
            pass
    rows = fetch_1h_bybit(symbol, start_ms, end_ms) if source == "bybit" else fetch_1h_okx(symbol, start_ms, end_ms)
    if len(rows) > 500:
        try:
            json.dump(rows, open(cache_path, "w", encoding="utf-8"))
        except Exception:
            pass
    return symbol, rows


def merge_1m_windows(windows, max_span_ms):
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


def fetch_1m_block(symbol, source, block_start_ms, block_end_ms):
    bars = {}
    if source == "bybit":
        qs = urllib.parse.urlencode({
            "category": "linear", "symbol": symbol, "interval": "1",
            "limit": 1000, "start": block_start_ms, "end": block_end_ms,
        })
        j = http_get_json(f"{BYBIT_BASE}/v5/market/kline?{qs}", extra_headers=bybit_headers())
        for r in (j or {}).get("result", {}).get("list", []):
            ts = int(r[0])
            if block_start_ms <= ts <= block_end_ms:
                bars[ts] = (float(r[1]), float(r[2]), float(r[3]), float(r[4]))
        time.sleep(0.025)
    else:
        base_coin = symbol[:-4] if symbol.endswith("USDT") else symbol
        inst_id = f"{base_coin}-USDT-SWAP"
        qs = urllib.parse.urlencode({
            "instId": inst_id, "bar": "1m", "limit": 300, "after": block_end_ms + 60_000,
        })
        j = http_get_json(f"{OKX_BASE}/api/v5/market/history-candles?{qs}")
        for r in (j or {}).get("data", []):
            ts = int(r[0])
            if block_start_ms <= ts <= block_end_ms:
                bars[ts] = (float(r[1]), float(r[2]), float(r[3]), float(r[4]))
        time.sleep(0.03)
    return bars


def precompute_1h(rows):
    n = len(rows)
    t = [r[0] for r in rows]
    o = [r[1] for r in rows]
    h = [r[2] for r in rows]
    l = [r[3] for r in rows]
    c = [r[4] for r in rows]

    atr24 = [0.0] * n
    atr_base = [0.0] * n
    trs = [0.0] * n
    trs[0] = h[0] - l[0]
    for i in range(1, n):
        trs[i] = max(h[i] - l[i], abs(h[i] - c[i - 1]), abs(l[i] - c[i - 1]))

    s_tr = 0.0
    for i in range(n):
        s_tr += trs[i]
        if i >= 24:
            s_tr -= trs[i - 24]
            atr24[i] = s_tr / 24.0
        else:
            atr24[i] = s_tr / float(i + 1)

    s_a = 0.0
    for i in range(n):
        s_a += atr24[i]
        if i >= 168:
            s_a -= atr24[i - 168]
            atr_base[i] = s_a / 168.0
        else:
            atr_base[i] = s_a / float(i + 1)

    hi_168 = [0.0] * n
    lo_168 = [0.0] * n
    for i in range(LB_HOURS, n):
        hi_168[i] = max(h[i - LB_HOURS:i])
        lo_168[i] = min(l[i - LB_HOURS:i])

    ci24 = [50.0] * n
    log24 = math.log10(24.0)
    for i in range(24, n):
        hh24 = max(h[i - 23:i + 1])
        ll24 = min(l[i - 23:i + 1])
        if hh24 > ll24:
            ratio = sum(trs[i - 23:i + 1]) / (hh24 - ll24)
            if ratio > 0.0:
                ci24[i] = 100.0 * math.log10(ratio) / log24

    ret168 = [0.0] * n
    for i in range(LB_HOURS, n):
        if c[i - LB_HOURS] > 0.0:
            ret168[i] = (c[i] - c[i - LB_HOURS]) / c[i - LB_HOURS]

    return {
        "t": t, "o": o, "h": h, "l": l, "c": c,
        "atr24": atr24, "atr_base": atr_base,
        "hi_168": hi_168, "lo_168": lo_168, "ci24": ci24, "ret168": ret168,
    }


def extract_t2_signals_1m(coin_data, funding_by_sym, source, eval_start_ms, end_ms):
    cands = []
    wins_by_sym = {sym: [] for sym in coin_data}
    max_span_ms = (980 * 60_000) if source == "bybit" else (290 * 60_000)

    for sym, ind in coin_data.items():
        t, o, h, l, c = ind["t"], ind["o"], ind["h"], ind["l"], ind["c"]
        atr24, atr_base = ind["atr24"], ind["atr_base"]
        hi_168, lo_168, ci24 = ind["hi_168"], ind["lo_168"], ind["ci24"]
        n = len(t)

        for i in range(LB_HOURS + 3, n):
            if t[i] < eval_start_ms or t[i] > end_ms:
                continue
            p = i - 1
            atr_p = atr24[p]
            rng = h[p] - l[p]
            if atr_p <= 1e-12 or rng <= 1e-12 or c[p] <= 0 or (atr_p / c[p]) < 0.0025:
                continue
            if ci24[p] > CI24_MAX:
                continue

            direction = None
            strength = impulse = 0.0
            if c[p] > hi_168[p]:
                strength = (c[p] - l[p]) / rng
                if strength >= CSTR_MIN:
                    direction = "LONG"
                    impulse = (c[p] - hi_168[p]) / atr_p
            elif c[p] < lo_168[p]:
                strength = (h[p] - c[p]) / rng
                if strength >= CSTR_MIN:
                    direction = "SHORT"
                    impulse = (lo_168[p] - c[p]) / atr_p

            if direction is None:
                continue

            cands.append({
                "sym": sym, "idx": i, "entry_ts": t[i], "dir": direction,
                "priority": strength + impulse, "atr_entry": atr_p, "atr_base": atr_base[p],
            })

            entry_px = o[i]
            is_long = (direction == "LONG")
            wins_by_sym[sym].append((t[i], t[i] + 119 * 60_000))
            sl_dist = max(TRAIL_ATR * atr_p, entry_px * 0.008)
            stop_px = (entry_px - sl_dist) if is_long else (entry_px + sl_dist)
            best = entry_px
            for k in range(i, min(n, i + 240)):
                hit_s = (l[k] <= stop_px) if is_long else (h[k] >= stop_px)
                if hit_s:
                    wins_by_sym[sym].append((t[k], t[k] + 59 * 60_000))
                    break
                if is_long:
                    if h[k] > best:
                        best = h[k]
                    stop_px = max(stop_px, best - TRAIL_ATR * atr24[k - 1])
                else:
                    if l[k] < best:
                        best = l[k]
                    stop_px = min(stop_px, best + TRAIL_ATR * atr24[k - 1])

    day_tag = f"{fmt_date(eval_start_ms)}_{fmt_date(end_ms)}"
    cache_1m_path = os.path.join(CACHE_DIR, f"{source}_1m_blocks_{day_tag}.json")
    bars_1m_by_sym = {sym: {} for sym in coin_data}
    loaded_cache = False

    if os.path.exists(cache_1m_path):
        try:
            raw_c = json.load(open(cache_1m_path, "r", encoding="utf-8"))
            for sym, mp in raw_c.items():
                if sym in bars_1m_by_sym:
                    bars_1m_by_sym[sym] = {int(k): tuple(v) for k, v in mp.items()}
            tot_1m = sum(len(v) for v in bars_1m_by_sym.values())
            if tot_1m > 50_000:
                print(f"  ⚡ Memuat cache 1-menit lokal ({source.upper()}): {tot_1m:,} bar siap pakai.")
                loaded_cache = True
        except Exception:
            pass

    if not loaded_cache:
        all_blocks = []
        for sym, wins in wins_by_sym.items():
            for bs, be in merge_1m_windows(wins, max_span_ms=max_span_ms):
                all_blocks.append((sym, bs, be))
        print(f"  ⏱️ Tarik cepat {len(all_blocks):,} blok 1-menit via merge_1m_windows ({MAX_WORKERS} worker • {source.upper()})...")
        done = 0
        with ThreadPoolExecutor(max_workers=MAX_WORKERS) as ex:
            futs = {ex.submit(fetch_1m_block, sym, source, bs, be): sym for sym, bs, be in all_blocks}
            for fut in as_completed(futs):
                sym = futs[fut]
                try:
                    bars_1m_by_sym[sym].update(fut.result())
                except Exception:
                    pass
                done += 1
                if done % 300 == 0 or done == len(all_blocks):
                    print(f"     ... progres 1m: {done:,}/{len(all_blocks):,} blok selesai")
        tot_1m = sum(len(v) for v in bars_1m_by_sym.values())
        print(f"  ✅ Total {tot_1m:,} bar 1-menit aktual dimuat.")
        try:
            ser = {s: {str(k): list(v) for k, v in mp.items()} for s, mp in bars_1m_by_sym.items()}
            json.dump(ser, open(cache_1m_path, "w", encoding="utf-8"))
        except Exception:
            pass

    cands.sort(key=lambda x: (x["entry_ts"], -x["priority"]))

    ts_to_idx = {s_k: {ind_v["t"][ii]: ii for ii in range(len(ind_v["t"]))} for s_k, ind_v in coin_data.items()}
    xs_cache = {}
    all_syms = list(coin_data.keys())

    def get_xs_rank(sym_q, p_ts_q):
        if p_ts_q not in xs_cache:
            arr = []
            for osym in all_syms:
                oi = ts_to_idx[osym].get(p_ts_q)
                if oi is not None:
                    arr.append((coin_data[osym]["ret168"][oi], osym))
            arr.sort(reverse=True)
            xs_cache[p_ts_q] = {osym: rk + 1 for rk, (_, osym) in enumerate(arr)}
        return xs_cache[p_ts_q].get(sym_q, max(1, len(all_syms) // 2))

    signals = []
    for cand in cands:
        sym = cand["sym"]
        ind = coin_data[sym]
        b1m = bars_1m_by_sym[sym]
        fser = funding_by_sym.get(sym, {"ts": [], "rate": []})

        i0 = cand["idx"]
        is_long = (cand["dir"] == "LONG")
        atr_entry = cand["atr_entry"]
        entry_ts = cand["entry_ts"]
        first_1m = b1m.get(entry_ts)
        entry_px = first_1m[0] if first_1m else ind["o"][i0]

        sl_dist = max(TRAIL_ATR * atr_entry, entry_px * 0.008)
        stop_px = (entry_px - sl_dist) if is_long else (entry_px + sl_dist)
        best_px = entry_px
        exit_ts = entry_ts
        exit_px = entry_px
        closed = False
        pyr_done = False
        pyr_px = 0.0
        pyr_ts = 0
        max_k = min(len(ind["t"]), i0 + 240)

        for k in range(i0, max_k):
            hr_ts = ind["t"][k]
            if hr_ts > end_ms:
                break
            atr_prev = ind["atr24"][k - 1] if ind["atr24"][k - 1] > 0 else atr_entry
            if hr_ts in b1m:
                for m in range(60):
                    mts = hr_ts + m * 60_000
                    if mts > end_ms:
                        break
                    b = b1m.get(mts)
                    if not b:
                        continue
                    _, hi, lo, cl = b
                    exit_px, exit_ts = cl, mts
                    if (lo <= stop_px) if is_long else (hi >= stop_px):
                        exit_px = stop_px
                        closed = True
                        break
                    if is_long:
                        if hi > best_px:
                            best_px = hi
                        gain_atr = (best_px - entry_px) / atr_prev
                        t_mult = TRAIL_TIGHT_ATR if gain_atr >= 8.0 else (TRAIL_MID_ATR if gain_atr >= 4.0 else TRAIL_ATR)
                        stop_px = max(stop_px, best_px - t_mult * atr_prev)
                        if (not pyr_done) and stop_px >= entry_px and (cl - entry_px) >= PYR_TRIG_ATR * atr_entry:
                            pyr_done = True
                            pyr_px = cl
                            pyr_ts = mts
                    else:
                        if lo < best_px:
                            best_px = lo
                        gain_atr = (entry_px - best_px) / atr_prev
                        t_mult = TRAIL_TIGHT_ATR if gain_atr >= 8.0 else (TRAIL_MID_ATR if gain_atr >= 4.0 else TRAIL_ATR)
                        stop_px = min(stop_px, best_px + t_mult * atr_prev)
                        if (not pyr_done) and stop_px <= entry_px and (entry_px - cl) >= PYR_TRIG_ATR * atr_entry:
                            pyr_done = True
                            pyr_px = cl
                            pyr_ts = mts
                if closed:
                    break
            else:
                hi, lo, cl = ind["h"][k], ind["l"][k], ind["c"][k]
                exit_px = cl
                exit_ts = hr_ts + 59 * 60_000
                if (lo <= stop_px) if is_long else (hi >= stop_px):
                    exit_px = stop_px
                    closed = True
                    break
                if is_long:
                    if hi > best_px:
                        best_px = hi
                    gain_atr = (best_px - entry_px) / atr_prev
                    t_mult = TRAIL_TIGHT_ATR if gain_atr >= 8.0 else (TRAIL_MID_ATR if gain_atr >= 4.0 else TRAIL_ATR)
                    stop_px = max(stop_px, best_px - t_mult * atr_prev)
                    if (not pyr_done) and stop_px >= entry_px and (cl - entry_px) >= PYR_TRIG_ATR * atr_entry:
                        pyr_done = True
                        pyr_px = cl
                        pyr_ts = hr_ts + 59 * 60_000
                else:
                    if lo < best_px:
                        best_px = lo
                    gain_atr = (entry_px - best_px) / atr_prev
                    t_mult = TRAIL_TIGHT_ATR if gain_atr >= 8.0 else (TRAIL_MID_ATR if gain_atr >= 4.0 else TRAIL_ATR)
                    stop_px = min(stop_px, best_px + t_mult * atr_prev)
                    if (not pyr_done) and stop_px <= entry_px and (entry_px - cl) >= PYR_TRIG_ATR * atr_entry:
                        pyr_done = True
                        pyr_px = cl
                        pyr_ts = hr_ts + 59 * 60_000

        gross_pct = ((exit_px - entry_px) / entry_px) if is_long else ((entry_px - exit_px) / entry_px)
        real_fc = calc_real_funding_cost_pct(fser, entry_ts, exit_ts, cand["dir"])
        pyr_gp = 0.0
        pyr_fc = 0.0
        if pyr_done and pyr_px > 0.0:
            pyr_gp = ((exit_px - pyr_px) / pyr_px) if is_long else ((pyr_px - exit_px) / pyr_px)
            pyr_fc = calc_real_funding_cost_pct(fser, pyr_ts, exit_ts, cand["dir"])
        p_ts_closed = ind["t"][i0 - 1]
        xs_rank = get_xs_rank(sym, p_ts_closed)
        signals.append({
            "sym": sym,
            "dir": cand["dir"],
            "entry_ts": entry_ts,
            "atr_entry": atr_entry,
            "atr_base": cand["atr_base"],
            "xs_rank": xs_rank,
            "out": {
                "entry_px": entry_px,
                "sl_dist": sl_dist,
                "exit_ts": exit_ts,
                "gross_pct": gross_pct,
                "real_fund_cost_pct": real_fc,
                "pyr_done": pyr_done,
                "pyr_gp": pyr_gp,
                "pyr_fc": pyr_fc,
            },
        })
    return signals


def run_capital_sim(signals, specs, start_ms, end_ms,
                    compound_frac=0.5, monthly_topup_usd=0.0, scale_cap=3.0,
                    fund_mult=1.0, slip_side=SLIP_S1_SIDE,
                    base_risk=BASE_RISK_PCT, lev_cap=LEVERAGE_T2,
                    hm_pct=HM_PCT, risk_cap=RISK_CAP_PCT, xs_boost=XS_BOOST, xs_dim=XS_DIM):
    """
    Simulasi Kronologis Murni 100% (`exit_ts <= ts`, Zero Equity Look-Ahead):
      - Posisi baru di `entry_ts` hanya mengunci slot, simbol, dan `used_margin`.
      - Ekuitas (`eq`), `TWRR MaxDD`, `Worst Day`, `WD_STEP` sweep, dan PID
        hanya diperbarui tepat pada saat posisi selesai (`exit_ts`) lewat min-heap.
    """
    eq = INIT_CAP
    base_cap = INIT_CAP
    vault = 0.0
    total_deposited = INIT_CAP
    topup_count = 0
    used_margin = 0.0

    nav, nav_peak, twrr_max_dd = 1.0, 1.0, 0.0
    seen_months = {fmt_ym(start_ms)}

    trades_log, ret_fracs = [], []
    day_pnl, day_start_eq = {}, {}
    month_pnl, month_wd = {}, {}

    # Min-heap posisi terbuka: (exit_ts, seq, sym, direction, margin, notional, gross_pct, fee_rt, eff_fc)
    pending_exits = []
    open_syms = set()
    open_dirs = {"LONG": 0, "SHORT": 0}
    seq_counter = 0

    def maybe_topup(cur_ts):
        nonlocal eq, base_cap, total_deposited, topup_count
        ym = fmt_ym(cur_ts)
        if ym not in seen_months:
            seen_months.add(ym)
            if monthly_topup_usd > 0.0:
                eq += monthly_topup_usd
                base_cap += monthly_topup_usd
                total_deposited += monthly_topup_usd
                topup_count += 1

    def settle_exits_up_to(cutoff_ts):
        nonlocal eq, base_cap, vault, used_margin, nav, nav_peak, twrr_max_dd
        mid_ts_split = start_ms + (end_ms - start_ms) // 2
        while pending_exits and pending_exits[0][0] <= cutoff_ts:
            ex_ts, _, ex_sym, ex_dir, margin, notional, gross_pct, fee_rt, eff_fc, pyr_done, pyr_gp, pyr_eff_fc = heapq.heappop(pending_exits)
            maybe_topup(ex_ts)
            open_syms.discard(ex_sym)
            open_dirs[ex_dir] = max(0, open_dirs.get(ex_dir, 0) - 1)
            used_margin = max(0.0, used_margin - margin)

            raw_pnl = (notional * gross_pct) - (notional * fee_rt) - (notional * eff_fc)
            if pyr_done:
                notional2 = notional * PYR_ADD_MULT
                raw_pnl += (notional2 * pyr_gp) - (notional2 * fee_rt) - (notional2 * pyr_eff_fc)
            pnl_usd = max(-margin, raw_pnl)
            eq_before = max(0.01, eq)
            ret_f = max(-0.95, pnl_usd / eq_before)
            eq = max(0.01, eq + pnl_usd)

            nav = max(1e-6, nav * (1.0 + ret_f))
            if nav > nav_peak:
                nav_peak = nav
            twrr_max_dd = max(twrr_max_dd, (nav_peak - nav) / nav_peak * 100.0)

            dk = fmt_date(ex_ts)
            ym = fmt_ym(ex_ts)
            if dk not in day_start_eq:
                day_start_eq[dk] = eq_before
                day_pnl[dk] = 0.0
            day_pnl[dk] += pnl_usd
            month_pnl[ym] = month_pnl.get(ym, 0.0) + pnl_usd

            # Sweep Profit per kelipatan WD_STEP ($10) tepat di waktu realisasi
            eff_cf = (1.0 if ex_ts < mid_ts_split else 0.0) if compound_frac < 0.0 else compound_frac
            while eq >= (base_cap + WD_STEP):
                comp_part = WD_STEP * eff_cf
                wd_part = WD_STEP - comp_part
                eq -= wd_part
                vault += wd_part
                base_cap += comp_part
                month_wd[ym] = month_wd.get(ym, 0.0) + wd_part

            ret_fracs.append(ret_f)
            trades_log.append(pnl_usd)

    for sig in signals:
        ts = sig["entry_ts"]
        if ts < start_ms or ts > end_ms:
            continue

        # 1. Selesaikan seluruh posisi yang sudah tutup (exit_ts <= ts) secara kronologis
        settle_exits_up_to(ts)
        maybe_topup(ts)

        if eq < 5.0:
            break

        sym = sig["sym"]
        if sym in open_syms:
            continue

        # 2. Homeostasis PID Tanpa Kunci Slot (bebas drawdown lock-in) + batas searah SD<=3
        if len(pending_exits) >= MAX_SLOTS:
            continue
        sig_dir = sig["dir"]
        if open_dirs.get(sig_dir, 0) >= MAX_SAME_DIR:
            continue

        dd_frac = (nav_peak - nav) / nav_peak if nav_peak > 0 else 0.0
        rm = 1.0
        if dd_frac >= 0.16:
            rm = 0.60
        elif dd_frac >= 0.10:
            rm = 0.75
        elif dd_frac >= 0.06:
            rm = 0.90

        # 3. Inverse-volatility PID dampener
        vd = 1.0
        if sig["atr_base"] > 0:
            vr = sig["atr_entry"] / sig["atr_base"]
            if vr > 1.6:
                vd = max(0.45, 1.6 / vr)

        raw_scale = max(1.0, base_cap / INIT_CAP)
        eff_scale = min(scale_cap, raw_scale) if scale_cap is not None else raw_scale
        eff_cap = min(eq, INIT_CAP * eff_scale)

        out = sig["out"]
        px = out["entry_px"]
        sp = specs.get(sym, {"min_qty": 0.0, "qty_step": 0.0, "min_notional": MIN_ORDER_USD, "max_lev": 25})
        eff_lev = min(lev_cap, float(sp["max_lev"]))

        # Cross-Sectional Relative Strength Weighting (Top-4 Leader LONG / Bottom-4 Laggard SHORT)
        xs_rank = sig.get("xs_rank", 5)
        is_leader = (sig_dir == "LONG" and xs_rank <= 4) or (sig_dir == "SHORT" and xs_rank >= 7)
        xs_mult = xs_boost if is_leader else xs_dim

        # House-Money Convexity (Kelly-Capped): modal pokok + sebagian profit cushion, dipagari plafon risiko atas
        house_cushion = max(0.0, eff_cap - total_deposited) if hm_pct > 0.0 else 0.0
        raw_risk_rate = base_risk + (house_cushion / max(eff_cap, 1.0)) * hm_pct
        eff_risk_rate = min(risk_cap, raw_risk_rate) if (risk_cap is not None and risk_cap > 0.0) else raw_risk_rate
        risk_usd = eff_cap * eff_risk_rate * rm * vd * xs_mult
        raw_not = risk_usd / max(out["sl_dist"] / px, 0.005)
        max_not = (eff_cap / float(MAX_SLOTS)) * 0.95 * eff_lev
        target_not = min(raw_not, max_not)

        if sp["qty_step"] > 0:
            qty = round_step_floor(target_not / px, sp["qty_step"])
            if qty < sp["min_qty"]:
                continue
            notional = qty * px
        else:
            notional = target_not

        if notional < max(MIN_ORDER_USD, sp["min_notional"]):
            continue

        pyr_done = out["pyr_done"]
        tot_mult = 1.0 + (PYR_ADD_MULT if pyr_done else 0.0)
        margin = (notional * tot_mult) / eff_lev
        free_margin = eq - used_margin
        if margin > free_margin * 0.95:
            continue

        fee_rt = 2.0 * (FEE_TAKER_SIDE + slip_side)
        raw_fc = out["real_fund_cost_pct"]
        eff_fc = (raw_fc * fund_mult) if raw_fc > 0 else raw_fc
        raw_pfc = out["pyr_fc"]
        pyr_eff_fc = (raw_pfc * fund_mult) if raw_pfc > 0 else raw_pfc

        # 4. Masukkan ke antrean exit (TIDAK mencatat PnL di entry_ts!)
        seq_counter += 1
        used_margin += margin
        open_syms.add(sym)
        open_dirs[sig_dir] = open_dirs.get(sig_dir, 0) + 1
        heapq.heappush(
            pending_exits,
            (out["exit_ts"], seq_counter, sym, sig_dir, margin, notional, out["gross_pct"], fee_rt, eff_fc, pyr_done, out["pyr_gp"], pyr_eff_fc),
        )

    # Selesaikan seluruh posisi tersisa di akhir periode secara kronologis
    settle_exits_up_to(float("inf"))

    tot = len(trades_log)
    wins = [x for x in trades_log if x > 0]
    losses = [x for x in trades_log if x <= 0]
    wr = (len(wins) / tot * 100.0) if tot > 0 else 0.0
    gw, gl = sum(wins), abs(sum(losses))
    pf = (gw / gl) if gl > 0 else (99.0 if gw > 0 else 0.0)

    total_wealth = eq + vault
    net_profit_usd = total_wealth - total_deposited
    roi_on_dep = (net_profit_usd / total_deposited * 100.0) if total_deposited > 0 else 0.0

    worst_day_pct = min(((dp / day_start_eq[dk]) * 100.0 for dk, dp in day_pnl.items() if day_start_eq[dk] > 0), default=0.0)
    worst_day_usd = min(day_pnl.values(), default=0.0)

    sorted_yms = sorted(month_pnl.keys())
    last6 = sorted_yms[-6:] if len(sorted_yms) >= 6 else sorted_yms
    y1_yms = sorted_yms[:12]
    y2_yms = sorted_yms[12:] if len(sorted_yms) > 12 else []

    return {
        "tot": tot, "wr": wr, "pf": pf, "twrr_dd": twrr_max_dd,
        "eq": eq, "base_cap": base_cap, "vault": vault,
        "total_deposited": total_deposited, "topup_count": topup_count,
        "wealth": total_wealth, "net_profit_usd": net_profit_usd, "roi_on_dep": roi_on_dep,
        "runrate_pnl_6m": sum(month_pnl.get(m, 0.0) for m in last6) / max(1, len(last6)),
        "runrate_wd_6m": sum(month_wd.get(m, 0.0) for m in last6) / max(1, len(last6)),
        "avg_wd_y1": sum(month_wd.get(m, 0.0) for m in y1_yms) / max(1, len(y1_yms)),
        "avg_wd_y2": (sum(month_wd.get(m, 0.0) for m in y2_yms) / max(1, len(y2_yms))) if y2_yms else 0.0,
        "ret_fracs": ret_fracs, "worst_day_pct": worst_day_pct, "worst_day_usd": worst_day_usd,
    }


def run_mc(ret_fracs, n_runs=2000, seed=42):
    if not ret_fracs:
        return {"bt_prob": 0.0, "sh_dd50": 0.0}
    rng = random.Random(seed)
    sh_dds = []
    for _ in range(n_runs):
        seq = ret_fracs[:]
        rng.shuffle(seq)
        eq, pk, mdd = 1.0, 1.0, 0.0
        for r in seq:
            eq = max(1e-6, eq * (1.0 + r))
            if eq > pk:
                pk = eq
            mdd = max(mdd, (pk - eq) / pk * 100.0)
        sh_dds.append(mdd)
    k_half = max(1, len(ret_fracs) // 2)
    bt_pos = 0
    for _ in range(n_runs):
        eq = 1.0
        for r in rng.choices(ret_fracs, k=k_half):
            eq = max(1e-6, eq * (1.0 + r))
        if eq > 1.0:
            bt_pos += 1
    return {
        "bt_prob": bt_pos / float(n_runs) * 100.0,
        "sh_dd50": sum(1 for d in sh_dds if d >= 50.0) / float(n_runs) * 100.0,
    }


def eval_scenario(label, signals, specs, start_ms, mid_ms, end_ms,
                  comp_frac, topup_usd, sc_cap, fund_mult=1.0, slip_side=SLIP_S1_SIDE,
                  base_risk=BASE_RISK_PCT, lev_cap=LEVERAGE_T2,
                  hm_pct=HM_PCT, risk_cap=RISK_CAP_PCT, xs_boost=XS_BOOST, xs_dim=XS_DIM):
    day_ms = 86_400_000
    roll_win = 90 if SCAN_DAYS >= 365 else 60
    span_roll = max(1, (end_ms - roll_win * day_ms) - start_ms)
    kw = dict(base_risk=base_risk, lev_cap=lev_cap, hm_pct=hm_pct, risk_cap=risk_cap, xs_boost=xs_boost, xs_dim=xs_dim)

    y1 = run_capital_sim(signals, specs, start_ms, mid_ms, comp_frac, topup_usd, sc_cap, fund_mult, slip_side, **kw)
    y2 = run_capital_sim(signals, specs, mid_ms, end_ms, comp_frac, topup_usd, sc_cap, fund_mult, slip_side, **kw)
    r = run_capital_sim(signals, specs, start_ms, end_ms, comp_frac, topup_usd, sc_cap, fund_mult, slip_side, **kw)

    r_gs, r_dds = [], []
    for k in range(12):
        rs = start_ms + int(span_roll * k / 11.0)
        rr = run_capital_sim(signals, specs, rs, min(end_ms, rs + roll_win * day_ms),
                             comp_frac, topup_usd, sc_cap, fund_mult, slip_side, **kw)
        r_gs.append(rr["net_profit_usd"])
        r_dds.append(rr["twrr_dd"])
    r_pos = sum(1 for g in r_gs if g > 0)
    r_wdd = max(r_dds) if r_dds else 0.0
    mc = run_mc(r["ret_fracs"], MC_RUNS)

    both_pos = (y1["net_profit_usd"] > 0 and y2["net_profit_usd"] > 0)
    is_go = both_pos and r["pf"] >= 1.15 and mc["bt_prob"] >= 85.0 and mc["sh_dd50"] < 5.0 and r["twrr_dd"] <= 35.0
    verdict = "✅ **GO**" if is_go else ("⚠️ **BATAS**" if (both_pos and r["pf"] >= 1.10) else "❌ **NO-GO**")

    row = (
        f"| **{label}** | `${r['total_deposited']:.0f}` (`{r['topup_count']}x`) → Cap `${r['base_cap']:.0f}` | "
        f"**`${r['net_profit_usd']:+.2f}`** (`{fmt_rp(r['net_profit_usd'])}`) | "
        f"WD `${r['vault']:.0f}` (`{fmt_rp(r['vault'])}`) | "
        f"**`${r['runrate_pnl_6m']:+.2f}/bln`** (`{fmt_rp(r['runrate_pnl_6m'])}`) | "
        f"**{r['wr']:.1f}%** / PF {r['pf']:.2f} / `-{r['twrr_dd']:.1f}%` | "
        f"`{r['worst_day_pct']:+.1f}%` (`${r['worst_day_usd']:+.1f}`) | "
        f"`{r_pos}/12` / `-{r_wdd:.1f}%` | `{mc['bt_prob']:.1f}%` / **`{mc['sh_dd50']:.1f}%`** | {verdict} |"
    )
    return row, r


def main():
    end_ms = int(time.time() * 1000)
    fetch_start_ms = end_ms - (SCAN_DAYS + 10) * 86_400_000
    eval_start_ms = end_ms - SCAN_DAYS * 86_400_000
    mid_ms = eval_start_ms + (end_ms - eval_start_ms) // 2

    source = detect_data_source()
    print(f"💰 UJI 1-MENIT {SCAN_DAYS} HARI — T2-SAUDAGAR-V5.1 (CAPPED HOUSE-MONEY) KRONOLOGIS MURNI exit_ts<=ts ({source.upper()} | Kurs Rp {USD_IDR:,.0f}/USD)...")

    specs = fetch_bybit_specs(SCAN_COINS) if source == "bybit" else {}
    funding_by_sym = {}

    raw_by_coin = {}
    with ThreadPoolExecutor(max_workers=4) as ex:
        futs = [ex.submit(load_1h_coin, sym, source, fetch_start_ms, end_ms) for sym in SCAN_COINS]
        for fut in as_completed(futs):
            sym, rows = fut.result()
            if len(rows) > 500:
                raw_by_coin[sym] = rows

    if not raw_by_coin:
        print("❌ Tidak ada data 1H yang berhasil diunduh.")
        sys.exit(1)

    if source == "bybit":
        print(f"  📡 Mengunduh riwayat Funding Rate riil Bybit untuk {len(raw_by_coin)} koin...")
        for sym in raw_by_coin:
            funding_by_sym[sym] = fetch_bybit_funding(sym, eval_start_ms, end_ms)

    coin_data = {sym: precompute_1h(rows) for sym, rows in raw_by_coin.items()}
    signals = extract_t2_signals_1m(coin_data, funding_by_sym, source, eval_start_ms, end_ms)
    print(f"  🎯 Total kandidat valid T2-Base (1-Menit): {len(signals):,} sinyal lintas {len(coin_data)} koin.")

    hdr = (
        "| Skenario Manajemen Modal (`T2-Saudagar-V5.1 Kronologis`, Modal Awal `$60`) | Setor Total → Cap Kerja Akhir | "
        "Net Profit Trading Murni (2 Thn) | Total Profit Diambil (WD 2 Thn) | Run-Rate 6 Bln Terakhir | "
        "WR / PF / TWRR MaxDD | Worst Day (`% / $`) | Roll 12x90H (`Pos / WorstDD`) | "
        "MC 2000x (`Prob / DD>=50%`) | Verdict |"
    )
    sep = "| :--- | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :---: |"
    fund_note = "Funding Riil Bybit" if source == "bybit" else "Estimasi Funding 0.01%/8H (OKX Fallback)"

    lines = [
        f"## 💰 UJI 1-MENIT {SCAN_DAYS} HARI — `TURBIN SAUDAGAR V5.1 (XS-RANK + CAPPED HOUSE-MONEY 2.25%)` ({source.upper()})",
        f"- **Rentang Data:** `{fmt_date(eval_start_ms)}` s/d `{fmt_date(end_ms)}` (`{len(coin_data)}` Koin) | **Kurs USD/IDR:** `Rp {USD_IDR:,.0f}` (`Rp 500rb = ${TOPUP_500K_USD:.2f}` · `Rp 1jt = ${TOPUP_1M_USD:.2f}`)",
        "- **Spesifikasi Upgrade:** **V5.1-Saudagar:** **XS-Rank `1.35×/0.75×`** · **Capped House-Money `+3%` (Cap `2.25%`)** · **BE-Pyramid `+0.75×` (`+3 ATR`)** · **ProgRatchet (`3.0→2.2→1.8`)** · **Lev `8×`** · **Risk `1.75%`** · **`SD<=3` · `CI24<=55`**",
        "- **Audit Kronologis:** **100% `exit_ts <= ts` via min-heap** (ekuitas, margin bebas, TWRR MaxDD, Worst Day, & WD sweep hanya diperbarui saat posisi tutup).",
        "",
        f"### 💎 BAGIAN 1: S1 Realistis ({fund_note} + Slip `0.015%`/sisi) — 10 Skenario Modal",
        hdr, sep,
    ]

    s1_res = []
    for lbl, cf, tu, sc in SCENARIOS:
        row, r = eval_scenario(lbl, signals, specs, eval_start_ms, mid_ms, end_ms, cf, tu, sc, 1.0, SLIP_S1_SIDE)
        lines.append(row)
        s1_res.append((lbl, r))

    lines.extend([
        "",
        "### 🔥 BAGIAN 2: Stress-Test S2 (Funding Bayar 2× + Slip 3× `0.045%`/sisi) — Seluruh 10 Skenario",
        hdr, sep,
    ])
    for lbl, cf, tu, sc in SCENARIOS:
        row2, _ = eval_scenario(f"[S2] {lbl}", signals, specs, eval_start_ms, mid_ms, end_ms, cf, tu, sc, 2.0, SLIP_S2_SIDE)
        lines.append(row2)

    lines.extend([
        "",
        "### 💵 BAGIAN 3: Evolusi Penghasilan Sampingan Bulanan (S1 Realistis — Dalam USD & Rupiah)",
        "| Skenario | Avg WD Tahun 1 (`/bln`) | Avg WD Tahun 2 (`/bln`) | Run-Rate WD 6 Bln Terakhir (`/bln`) | Total Kekayaan Akhir (`Cap + WD`) | ROI Murni atas Modal Setor |",
        "| :--- | :---: | :---: | :---: | :---: | :---: |",
    ])
    for lbl, r in s1_res:
        lines.append(
            f"| **{lbl}** | `${r['avg_wd_y1']:.2f}` (`{fmt_rp(r['avg_wd_y1'])}`) | "
            f"`${r['avg_wd_y2']:.2f}` (`{fmt_rp(r['avg_wd_y2'])}`) | "
            f"**`${r['runrate_wd_6m']:.2f}` (`{fmt_rp(r['runrate_wd_6m'])}`)** | "
            f"`${r['wealth']:.2f}` (`{fmt_rp(r['wealth'])}`) | **`{r['roi_on_dep']:+.1f}%`** |"
        )

    # BAGIAN 4: Arena Perbandingan 4 Profil Risiko Mesin Saudagar (1x Run Bybit)
    lines.extend([
        "",
        "### 👑 BAGIAN 4: Arena Perbandingan 4 Profil Mesin Saudagar (S1 & S2 pada `C8 Mode Saudagar` & `C9 Mode Sultan`)",
        "| Profil Mesin (Setor `Rp 24,11jt` = `\$60` + Rp 1jt/bln) | Net Profit `C8` (S1 / S2) | Avg WD Thn 2 `C8` (S1) | Net Profit `C9` 100% Comp (S1 / S2) | Run-Rate 6 Bln `C9` (S1) | TWRR MaxDD `C8` (S1 / S2) | Worst Day `C8` (S1) | PF `C8` (S1 / S2) |",
        "| :--- | :---: | :---: | :---: | :---: | :---: | :---: | :---: |",
    ])
    profiles = [
        ("A. V4-PropFirm (Risk 0.65% · Lev 5× · Anti-DD)",         0.0065, 5.0, 0.00, None,   1.00, 1.00),
        ("B. V4 Konservatif (Risk 1.75% · Lev 5×)",                0.0175, 5.0, 0.00, None,   1.00, 1.00),
        ("C. V5.1a XS-Only (XS 1.35/0.75 · HM 0% · Lev 8×)",       0.0175, 8.0, 0.00, None,   1.35, 0.75),
        ("D. V5.1c Saudagar Optimal (XS + HM 3% Cap 2.25% · 8×)",  0.0175, 8.0, 0.03, 0.0225, 1.35, 0.75),
    ]
    for pname, prisk, plev, phm, prcap, pxb, pxd in profiles:
        pkw = dict(base_risk=prisk, lev_cap=plev, hm_pct=phm, risk_cap=prcap, xs_boost=pxb, xs_dim=pxd)
        c8_s1 = run_capital_sim(signals, specs, eval_start_ms, end_ms, -1.0, TOPUP_1M_USD, None, 1.0, SLIP_S1_SIDE, **pkw)
        c8_s2 = run_capital_sim(signals, specs, eval_start_ms, end_ms, -1.0, TOPUP_1M_USD, None, 2.0, SLIP_S2_SIDE, **pkw)
        c9_s1 = run_capital_sim(signals, specs, eval_start_ms, end_ms,  1.0, TOPUP_1M_USD, None, 1.0, SLIP_S1_SIDE, **pkw)
        c9_s2 = run_capital_sim(signals, specs, eval_start_ms, end_ms,  1.0, TOPUP_1M_USD, None, 2.0, SLIP_S2_SIDE, **pkw)
        lines.append(
            f"| **{pname}** | **`{fmt_rp(c8_s1['net_profit_usd'])}`** / `{fmt_rp(c8_s2['net_profit_usd'])}` | "
            f"**`{fmt_rp(c8_s1['avg_wd_y2'])}/bln`** | "
            f"**`{fmt_rp(c9_s1['net_profit_usd'])}`** / `{fmt_rp(c9_s2['net_profit_usd'])}` | "
            f"**`{fmt_rp(c9_s1['runrate_pnl_6m'])}/bln`** | "
            f"`-{c8_s1['twrr_dd']:.1f}%` / `-{c8_s2['twrr_dd']:.1f}%` | "
            f"`{c8_s1['worst_day_pct']:+.1f}%` | "
            f"`{c8_s1['pf']:.2f}` / `{c8_s2['pf']:.2f}` |"
        )

    report = "\n".join(lines)
    print("\n" + report)
    summary_path = os.getenv("GITHUB_STEP_SUMMARY", "").strip()
    if summary_path:
        with open(summary_path, "a", encoding="utf-8") as f:
            f.write(report + "\n")


if __name__ == "__main__":
    main()
