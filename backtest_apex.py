import os
import time
import math
import json
import bisect
import random
import urllib.parse
import urllib.request
from collections import deque
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timezone

# ==============================================================================
# UJI 1-MENIT 730 HARI — SISTEM MEMORI & PEMBELAJARAN ADAPTIF (F3 COMBO B5+S4+P2)
# ==============================================================================
# Menguji apakah sistem memori (belajar dari histori transaksi tertutup secara
# kronologis / online learning, STRICT ZERO LOOK-AHEAD) benar-benar meningkatkan
# profitabilitas dan manajemen risiko dibanding Champion Statis B5+S4+P2:
#   - M0: Baseline Statis B5+S4+P2 (OI Veto > +0.8% + L3 Flush FL, tanpa memori)
#   - M1: Cooldown Per-Koin 24 Jam pasca-SL / rugi berat
#   - M2: Per-Coin Loss-Streak Dampener (lot 0.5x setelah rugi beruntun di koin sama)
#   - M3: Rolling Coin-Dir PF Gate (jendela 15 trade per koin-arah, probe 0.4x jika dingin)
#   - M4: Bayesian EWMA Regime Memory (Koin×Arah + ADX + Jam Sesi, lot 0.5x–1.25x)
#   - M5: Bayesian EWMA Defensive Only (sama seperti M4, tapi hanya memangkas 0.5x–1.0x)
#   - M6: Online Logistic Regression (SGD + L2 murni stdlib, belajar fitur entry)
#   - M7: Portfolio Equity-Curve Memory (throttle 0.6x saat portofolio dingin)
#   - M8: Combo Defensive (Cooldown 12H pasca-SL + Bayesian EWMA Defensive M5)
#
# Arsitektur Memori: 100% Pure Python 3.11 stdlib, serializable ke JSON (<5 KB)
# untuk integrasi langsung dengan GitHub Actions / Google Sheets / Bybit V5.
# ==============================================================================

BYBIT_BASE = os.getenv("BYBIT_API_BASE", "https://api.bybit.com").rstrip("/")
RELAY_SECRET = os.getenv("RELAY_SECRET", "").strip()
SCAN_DAYS = int(os.getenv("SCAN_DAYS", "730"))
MC_RUNS = int(os.getenv("MC_RUNS", "2000"))
MAX_WORKERS = int(os.getenv("MAX_WORKERS", "6"))

P6_SYMBOLS = ["ETHUSDT", "SOLUSDT", "XRPUSDT", "DOGEUSDT", "BNBUSDT", "AVAXUSDT"]
BLUECHIPS = {"ETHUSDT", "BTCUSDT"}

# Parameter Champion Terkunci: F3 COMBO B5 + S4 + P2
INIT_CAP = 60.0
WD_STEP = 10.0
MAX_SLOTS = 4
ALT_BASE_USD = 25.0
HYBRID_SCALE_CAP = 3.0

FEE_MAKER_SIDE = 0.0002
FEE_TAKER_SIDE = 0.00055
LEVERAGE_F3 = 100
DAILY_LOSS_KILL = 0.04
MIN_ORDER_USD = 5.0

ADX_4H_MAX = 25.0
RSI_LONG = 38.0
RSI_SHORT = 62.0
STEP2 = 0.008
STEP3 = 0.016
TP_L1_PCT = 0.012
TP_AVG_PCT = 0.0065
FUND_VETO_S4 = 0.0005
OI_VETO_P2 = 0.008
OI_FLUSH_THRESH = -0.015


# ==============================================================================
# MODUL MEMORI ADAPTIF F3 COMBO (SIAP PAKAI UNTUK BACKTEST & PRODUKSI LIVE)
# ==============================================================================
class F3TradeMemory:
    """
    Sistem penyimpanan memori online (Zero Look-Ahead) untuk F3 COMBO.
    Semua pembaruan (record_close) HANYA dipanggil setelah posisi benar-benar
    ditutup (exit_ts <= current_ts). State ringan (<5 KB) dan bisa disimpan/muat
    dalam format JSON (to_dict / from_dict).
    """

    def __init__(self, mode="M0"):
        self.mode = mode
        # Memori per (sym, dir)
        self.cd_win_hist = {}        # (sym, dir) -> deque of (pnl_pct, is_win)
        self.coin_last_sl_ts = {}    # sym -> last heavy loss / SL exit_ts
        self.coin_loss_streak = {}   # sym -> int consecutive losses

        # Bayesian EWMA Regime Memory (shrunk toward neutral prior)
        self.ewma_cd = {}            # (sym, dir) -> {"n": int, "val": float}
        self.ewma_adx = {}           # adx_bucket -> {"n": int, "val": float}
        self.ewma_hour = {}          # hour_bucket -> {"n": int, "val": float}

        # Portfolio-level recent memory
        self.port_recent = deque(maxlen=10)  # deque of pnl_pct

        # Online Logistic Regression (SGD + L2) murni stdlib (8 fitur)
        self.sgd_w = [0.0] * 8
        self.sgd_n = 0
        self.sgd_lr = 0.05
        self.sgd_l2 = 0.02

        # Statistik audit pembelajaran
        self.stat_cooldown = 0
        self.stat_scaled_dn = 0
        self.stat_scaled_up = 0
        self.stat_skipped = 0

    @staticmethod
    def _adx_bucket(adx_val):
        if adx_val is None or adx_val < 15.0:
            return "ADX_LOW"
        if adx_val < 20.0:
            return "ADX_MID"
        return "ADX_HIGH"

    @staticmethod
    def _hour_bucket(ts_ms):
        hr = datetime.fromtimestamp(ts_ms / 1000.0, tz=timezone.utc).hour
        return "EU_07_11" if hr < 12 else "US_12_15"

    @staticmethod
    def _sigmoid(z):
        z = max(-20.0, min(20.0, z))
        return 1.0 / (1.0 + math.exp(-z))

    def _build_features(self, sig):
        sym, direction = sig["sym"], sig["dir"]
        rsi = sig["rsi_15m"]
        rsi_dist = ((RSI_LONG - rsi) / 15.0) if direction == "LONG" else ((rsi - RSI_SHORT) / 15.0)
        rsi_dist = max(-1.0, min(2.0, rsi_dist))
        adx_norm = ((sig["adx_4h"] or 18.0) - 18.0) / 10.0
        oi_c = max(-0.05, min(0.05, sig["oi_chg_1h"] or 0.0)) * 20.0
        ret_signed = (sig["ret_1h"] if direction == "LONG" else -sig["ret_1h"]) * 25.0
        ret_signed = max(-2.0, min(2.0, ret_signed))
        flush_f = 1.0 if sig["is_oi_flush"] else 0.0
        hr = datetime.fromtimestamp(sig["entry_ts"] / 1000.0, tz=timezone.utc).hour
        hr_norm = (hr - 11.5) / 4.5
        cd_rec = self.ewma_cd.get((sym, direction), {"n": 0, "val": 0.0015})
        cd_score = max(-1.0, min(1.0, cd_rec["val"] * 100.0))
        return [1.0, rsi_dist, adx_norm, oi_c, ret_signed, flush_f, hr_norm, cd_score]

    def _bayesian_score(self, store, key, prior=0.0015, prior_w=6.0):
        rec = store.get(key)
        if not rec or rec["n"] == 0:
            return prior
        n = rec["n"]
        return (rec["val"] * n + prior * prior_w) / (n + prior_w)

    def _update_ewma(self, store, key, val, alpha=0.18, prior=0.0015):
        rec = store.get(key)
        if not rec:
            store[key] = {"n": 1, "val": prior * (1.0 - alpha) + val * alpha}
        else:
            rec["n"] += 1
            rec["val"] = rec["val"] * (1.0 - alpha) + val * alpha

    def evaluate(self, sig, current_ts):
        """
        Mengembalikan (allow: bool, lot_mult: float) murni dari memori trade
        yang sudah tertutup sebelum current_ts.
        """
        if self.mode == "M0":
            return True, 1.0

        sym = sig["sym"]
        direction = sig["dir"]
        cd_key = (sym, direction)

        # M1: Cooldown per-koin 24 jam pasca-SL
        if self.mode == "M1":
            last_sl = self.coin_last_sl_ts.get(sym, 0)
            if last_sl > 0 and (current_ts - last_sl) < 24 * 3_600_000:
                self.stat_cooldown += 1
                return False, 0.0
            return True, 1.0

        # M2: Per-Coin Loss-Streak Dampener (0.5x lot setelah >=1 loss beruntun)
        if self.mode == "M2":
            streak = self.coin_loss_streak.get(sym, 0)
            if streak >= 2:
                self.stat_scaled_dn += 1
                return True, 0.50
            if streak == 1:
                self.stat_scaled_dn += 1
                return True, 0.70
            return True, 1.0

        # M3: Rolling Coin-Dir Profit Factor Gate (W=15, warmup 8 trade)
        if self.mode == "M3":
            hist = self.cd_win_hist.get(cd_key)
            if hist and len(hist) >= 8:
                gw = sum(x for x in hist if x > 0)
                gl = abs(sum(x for x in hist if x <= 0))
                pf = (gw / gl) if gl > 1e-9 else 5.0
                if pf < 0.70:
                    self.stat_scaled_dn += 1
                    return True, 0.40  # Probe lot agar memori tetap belajar saat pulih
                if pf < 1.00:
                    self.stat_scaled_dn += 1
                    return True, 0.65
            return True, 1.0

        # M4 & M5: Bayesian EWMA Contextual Regime Memory
        if self.mode in ("M4", "M5", "M8"):
            if self.mode == "M8":
                last_sl = self.coin_last_sl_ts.get(sym, 0)
                if last_sl > 0 and (current_ts - last_sl) < 12 * 3_600_000:
                    self.stat_cooldown += 1
                    return False, 0.0

            s_cd = self._bayesian_score(self.ewma_cd, cd_key, prior=0.0015, prior_w=8.0)
            s_adx = self._bayesian_score(self.ewma_adx, self._adx_bucket(sig["adx_4h"]), prior=0.0015, prior_w=10.0)
            s_hr = self._bayesian_score(self.ewma_hour, self._hour_bucket(current_ts), prior=0.0015, prior_w=10.0)
            # Bobot kombinasi: 50% Coin-Dir, 25% ADX Regime, 25% Session Hour
            comp = 0.50 * s_cd + 0.25 * s_adx + 0.25 * s_hr
            # Baseline prior = +0.0015 (+0.15% net/notional); skala rasio secara halus
            ratio = comp / 0.0015
            if self.mode == "M4":
                mult = max(0.50, min(1.25, 0.50 + 0.50 * ratio))
            else:
                # M5 & M8: Defensive Only (hanya pangkas saat dingin, tidak pernah > 1.0x)
                mult = max(0.50, min(1.00, 0.50 + 0.50 * ratio))
            if mult < 0.96:
                self.stat_scaled_dn += 1
            elif mult > 1.04:
                self.stat_scaled_up += 1
            return True, mult

        # M6: Online Logistic Regression (SGD + L2)
        if self.mode == "M6":
            if self.sgd_n < 40:
                return True, 1.0
            x = self._build_features(sig)
            p_win = self._sigmoid(sum(w * xi for w, xi in zip(self.sgd_w, x)))
            if p_win < 0.72:
                self.stat_skipped += 1
                return False, 0.0
            if p_win < 0.78:
                self.stat_scaled_dn += 1
                return True, 0.60
            if p_win >= 0.87:
                self.stat_scaled_up += 1
                return True, 1.15
            return True, 1.0

        # M7: Portfolio Equity-Curve Memory (Throttle saat portofolio dingin)
        if self.mode == "M7":
            if len(self.port_recent) >= 6:
                gw = sum(x for x in self.port_recent if x > 0)
                gl = abs(sum(x for x in self.port_recent if x <= 0))
                pf = (gw / gl) if gl > 1e-9 else 5.0
                recent5 = list(self.port_recent)[-5:]
                losses5 = sum(1 for x in recent5 if x <= 0)
                if pf < 0.90 or losses5 >= 2:
                    self.stat_scaled_dn += 1
                    return True, 0.60
            return True, 1.0

        return True, 1.0

    def record_close(self, trade_rec):
        """Catat hasil transaksi yang SUDAH TUTUP ke dalam memori."""
        sym = trade_rec["sym"]
        direction = trade_rec["dir"]
        cd_key = (sym, direction)
        net_pct = trade_rec["net_pct_notional"]
        is_win = trade_rec["pnl_usd"] > 0.0
        exit_ts = trade_rec["exit_ts"]

        # 1. SL / Heavy-Loss Cooldown tracker
        if trade_rec["hit_sl"] or trade_rec["eq_ret"] <= -0.015:
            self.coin_last_sl_ts[sym] = max(self.coin_last_sl_ts.get(sym, 0), exit_ts)

        # 2. Loss streak per coin
        if is_win:
            self.coin_loss_streak[sym] = 0
        else:
            self.coin_loss_streak[sym] = self.coin_loss_streak.get(sym, 0) + 1

        # 3. Rolling Coin-Dir history (W=15)
        if cd_key not in self.cd_win_hist:
            self.cd_win_hist[cd_key] = deque(maxlen=15)
        self.cd_win_hist[cd_key].append(net_pct)

        # 4. Bayesian EWMA updates (klip outlier agar satu flash crash tidak merusak memori)
        clipped = max(-0.025, min(0.015, net_pct))
        self._update_ewma(self.ewma_cd, cd_key, clipped, alpha=0.18)
        self._update_ewma(self.ewma_adx, self._adx_bucket(trade_rec["adx_4h"]), clipped, alpha=0.12)
        self._update_ewma(self.ewma_hour, self._hour_bucket(trade_rec["entry_ts"]), clipped, alpha=0.12)

        # 5. Portfolio recent memory
        self.port_recent.append(trade_rec["eq_ret"])

        # 6. Online Logistic Regression SGD step (strictly on closed trade)
        x = trade_rec["features"]
        y = 1.0 if is_win else 0.0
        p = self._sigmoid(sum(w * xi for w, xi in zip(self.sgd_w, x)))
        err = p - y
        lr = self.sgd_lr / (1.0 + 0.002 * self.sgd_n)
        for j in range(len(self.sgd_w)):
            reg = (self.sgd_l2 * self.sgd_w[j]) if j > 0 else 0.0
            self.sgd_w[j] -= lr * (err * x[j] + reg)
        self.sgd_n += 1

    def to_dict(self):
        """Ekspor state memori ke JSON ringan (<5 KB) untuk penyimpanan produksi."""
        return {
            "mode": self.mode,
            "coin_last_sl_ts": self.coin_last_sl_ts,
            "coin_loss_streak": self.coin_loss_streak,
            "ewma_cd": {f"{k[0]}|{k[1]}": v for k, v in self.ewma_cd.items()},
            "ewma_adx": self.ewma_adx,
            "ewma_hour": self.ewma_hour,
            "port_recent": list(self.port_recent),
            "sgd_w": [round(w, 6) for w in self.sgd_w],
            "sgd_n": self.sgd_n,
        }


# ==============================================================================
# KONFIGURASI SKENARIO PENGUJIAN (M0 s/d M8)
# ==============================================================================
MEMORY_CONFIGS = [
    ("M0. Baseline B5+S4+P2 (No Memory)", "M0"),
    ("M1. Cooldown Per-Koin 24H Pasca-SL", "M1"),
    ("M2. Loss-Streak Dampener (0.7x/0.5x)", "M2"),
    ("M3. Rolling Coin-Dir PF Gate (W=15)", "M3"),
    ("M4. Bayesian EWMA Regime (0.5x–1.25x)", "M4"),
    ("M5. Bayesian EWMA Defensive (0.5x–1.0x)", "M5"),
    ("M6. Online Logistic SGD (Pwin Filter)", "M6"),
    ("M7. Portfolio Equity-Curve Throttle", "M7"),
    ("M8. Combo Def (CD 12H + Bayesian M5)", "M8"),
]


# ==============================================================================
# UTILITAS API BYBIT V5 & INDIKATOR (IDENTIK DENGAN MESIN B5+S4+P2)
# ==============================================================================
def fmt_date(ts_ms):
    return datetime.fromtimestamp(ts_ms / 1000.0, tz=timezone.utc).strftime("%Y-%m-%d")


def round_step_floor(val, step):
    return val if step <= 0 else math.floor((val + 1e-12) / step) * step


def round_step_ceil(val, step):
    return val if step <= 0 else math.ceil((val - 1e-12) / step) * step


def _headers():
    h = {"Accept": "application/json", "User-Agent": "ApexF3AdaptiveMemory1m/1.0"}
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


def fetch_open_interest_1h(symbol, start_ms, end_ms):
    rows = {}
    cur_end = end_ms
    max_pages = int((end_ms - start_ms) / (200 * 3_600_000)) + 15
    for _ in range(max_pages):
        res = api_get("/v5/market/open-interest", {
            "category": "linear", "symbol": symbol,
            "intervalTime": "1h", "limit": 200, "endTime": cur_end,
        })
        raw = res.get("list", [])
        if not raw:
            break
        oldest = None
        for r in raw:
            ts = int(r["timestamp"])
            val = float(r["openInterest"])
            if ts >= start_ms - 86_400_000:
                rows[ts] = val
            if oldest is None or ts < oldest:
                oldest = ts
        if oldest is None or oldest <= start_ms - 86_400_000:
            break
        cur_end = oldest - 1
        time.sleep(0.025)
    sorted_items = sorted(rows.items(), key=lambda x: x[0])
    return {"ts": [x[0] for x in sorted_items], "oi": [x[1] for x in sorted_items]}


def fetch_account_ratio_1h(symbol, start_ms, end_ms):
    rows = {}
    cur_end = end_ms
    max_pages = int((end_ms - start_ms) / (500 * 3_600_000)) + 12
    for _ in range(max_pages):
        res = api_get("/v5/market/account-ratio", {
            "category": "linear", "symbol": symbol,
            "period": "1h", "limit": 500, "endTime": cur_end,
        })
        raw = res.get("list", [])
        if not raw:
            break
        oldest = None
        for r in raw:
            ts = int(r["timestamp"])
            buy_r = float(r["buyRatio"])
            if ts >= start_ms - 86_400_000:
                rows[ts] = buy_r
            if oldest is None or ts < oldest:
                oldest = ts
        if oldest is None or oldest <= start_ms - 86_400_000:
            break
        cur_end = oldest - 1
        time.sleep(0.025)
    sorted_items = sorted(rows.items(), key=lambda x: x[0])
    return {"ts": [x[0] for x in sorted_items], "buy": [x[1] for x in sorted_items]}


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


def get_last_settled_funding(fund_series, entry_ts_ms):
    ts_list = fund_series.get("ts", [])
    if not ts_list:
        return 0.0001
    idx = bisect.bisect_left(ts_list, entry_ts_ms) - 1
    return fund_series["rate"][idx] if idx >= 0 else 0.0001


def calc_real_funding_cost_pct(fund_series, entry_ts_ms, exit_ts_ms, direction):
    ts_list = fund_series.get("ts", [])
    rates = fund_series.get("rate", [])
    if not ts_list:
        eight_h = 8 * 3_600_000
        first_s = ((entry_ts_ms // eight_h) + 1) * eight_h
        cnt = 0 if first_s > exit_ts_ms else int((exit_ts_ms - first_s) // eight_h) + 1
        return cnt * 0.0001 if direction == "LONG" else -cnt * 0.0001
    lo = bisect.bisect_right(ts_list, entry_ts_ms)
    hi = bisect.bisect_right(ts_list, exit_ts_ms)
    total_rate = 0.0
    for i in range(lo, hi):
        r = rates[i]
        total_rate += r if direction == "LONG" else -r
    return total_rate


def get_oi_chg_1h(oi_series, sig_close_ms):
    ts_list = oi_series.get("ts", [])
    vals = oi_series.get("oi", [])
    if len(ts_list) < 2:
        return None
    idx = bisect.bisect_right(ts_list, sig_close_ms) - 1
    if idx < 1:
        return None
    if (sig_close_ms - ts_list[idx]) > 2 * 3_600_000 or (ts_list[idx] - ts_list[idx - 1]) > 2 * 3_600_000:
        return None
    prev_oi = vals[idx - 1]
    return ((vals[idx] - prev_oi) / prev_oi) if prev_oi > 1e-12 else None


def get_ls_chg_1h(ls_series, sig_close_ms):
    ts_list = ls_series.get("ts", [])
    vals = ls_series.get("buy", [])
    if len(ts_list) < 2:
        return None
    idx = bisect.bisect_right(ts_list, sig_close_ms) - 1
    if idx < 1 or (sig_close_ms - ts_list[idx]) > 2 * 3_600_000:
        return None
    return vals[idx] - vals[idx - 1]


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
    tr, pdm, mdm = [0.0] * n, [0.0] * n, [0.0] * n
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
    bias_out, adx_out = [0] * n, [None] * n
    htf_idx, m_htf = -1, len(htf_t)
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
    c = kl["c"]
    ret1h = [0.0] * len(c)
    for i in range(4, len(c)):
        if c[i - 4] > 0:
            ret1h[i] = (c[i] - c[i - 4]) / c[i - 4]
    return {
        "t": kl["t"], "o": kl["o"], "h": kl["h"], "l": kl["l"], "c": c,
        "rsi14": calc_rsi_series(c, 14),
        "atr14": calc_atr_series(kl["h"], kl["l"], c, 14),
        "bias_1h": b1h, "adx_4h": adx4h, "ret_1h": ret1h,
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


def simulate_m5_1m_fixed(entry_ts, p1, direction, bars_1m, fund_series, layer_mults):
    is_long = (direction == "LONG")
    layer_pxs = [
        p1,
        p1 * (1.0 - STEP2) if is_long else p1 * (1.0 + STEP2),
        p1 * (1.0 - STEP3) if is_long else p1 * (1.0 + STEP3),
    ]
    sl_px = layer_pxs[-1] * (1.0 - 0.015) if is_long else layer_pxs[-1] * (1.0 + 0.015)

    filled_layers = 1
    tot_units = layer_mults[0]
    tot_cost = layer_mults[0] * p1
    max_hold_min = 480
    exit_ts = entry_ts + max_hold_min * 60_000
    last_close = p1
    exit_px = p1
    exit_fee, exit_is_taker = FEE_TAKER_SIDE, 1.0
    hit_sl = False

    for m in range(1, max_hold_min + 1):
        ts = entry_ts + m * 60_000
        bar = bars_1m.get(ts)
        if not bar:
            continue
        op, hi, lo, cl = bar
        last_close = cl

        if (lo <= sl_px) if is_long else (hi >= sl_px):
            while filled_layers < len(layer_mults):
                nxt_px = layer_pxs[filled_layers]
                u = layer_mults[filled_layers]
                tot_units += u
                tot_cost += u * nxt_px
                filled_layers += 1
            exit_ts, exit_px = ts, sl_px
            exit_fee, exit_is_taker = FEE_TAKER_SIDE, 1.0
            hit_sl = True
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
            cur_tp_pct = TP_L1_PCT if filled_layers == 1 else TP_AVG_PCT
            tp_px = avg_entry * (1.0 + cur_tp_pct) if is_long else avg_entry * (1.0 - cur_tp_pct)
            if (hi >= tp_px) if is_long else (lo <= tp_px):
                exit_ts, exit_px = ts, tp_px
                exit_fee, exit_is_taker = FEE_MAKER_SIDE, 0.0
                break
    else:
        exit_px = last_close

    avg_entry = tot_cost / tot_units
    gross_pct = ((exit_px - avg_entry) / avg_entry) if is_long else ((avg_entry - exit_px) / avg_entry)
    return {
        "exit_ts": exit_ts,
        "entry_px": avg_entry,
        "gross_pct": gross_pct,
        "base_fee_rt": FEE_MAKER_SIDE + exit_fee,
        "taker_sides": exit_is_taker,
        "size_mult": tot_units,
        "hit_sl": hit_sl,
        "real_fund_cost_pct": calc_real_funding_cost_pct(fund_series, entry_ts, exit_ts, direction),
    }


def extract_signals(features_by_sym, funding_by_sym, oi_by_sym, ls_by_sym, start_ms, end_ms):
    cands_by_sym = {}
    all_blocks = []
    for sym, f in features_by_sym.items():
        t, rsi14, atr14, c = f["t"], f["rsi14"], f["atr14"], f["c"]
        b1h, adx4h, ret1h = f["bias_1h"], f["adx_4h"], f["ret_1h"]
        cands, wins = [], []
        for i in range(120, len(t) - 40):
            if t[i] < start_ms - 86_400_000 or t[i] > end_ms:
                continue
            if not is_liquid_session(t[i]) or rsi14[i] is None or atr14[i] is None:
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
            sig_close_ms = t[i] + 900_000
            cands.append((sig_close_ms, c[i], atr14[i], direction, ret1h[i], rsi14[i], adx4h[i]))
            wins.append((sig_close_ms, sig_close_ms + 515 * 60_000))
        cands_by_sym[sym] = cands
        for bs, be in merge_1m_windows(wins):
            all_blocks.append((sym, bs, be))

    bars_1m_by_sym = {sym: {} for sym in features_by_sym}
    print(f"  ⏱️ Tarik cepat {len(all_blocks)} blok 1-menit khusus B5+S4+P2 ({MAX_WORKERS} worker)...")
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

    merged = []
    for sym, cands in cands_by_sym.items():
        b1m = bars_1m_by_sym.get(sym, {})
        fser = funding_by_sym.get(sym, {"ts": [], "rate": []})
        oiser = oi_by_sym.get(sym, {"ts": [], "oi": []})
        lsser = ls_by_sym.get(sym, {"ts": [], "buy": []})

        for sig_close_ms, c15_val, atr15_val, direction, ret_1h, rsi_val, adx_val in cands:
            is_long = (direction == "LONG")
            limit_px = (c15_val - 0.12 * atr15_val) if is_long else (c15_val + 0.12 * atr15_val)
            entry_ts, p1 = None, None
            for m in range(30):
                ts = sig_close_ms + m * 60_000
                bar = b1m.get(ts)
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
                continue

            oi_chg = get_oi_chg_1h(oiser, sig_close_ms)
            ls_chg = get_ls_chg_1h(lsser, sig_close_ms)
            last_fr = get_last_settled_funding(fser, entry_ts)

            is_oi_flush = False
            if oi_chg is not None and oi_chg <= OI_FLUSH_THRESH:
                if ls_chg is None or (is_long and ls_chg <= 0.0) or ((not is_long) and ls_chg >= 0.0):
                    is_oi_flush = True

            layer_mults = [1.25, 2.0, 2.75] if is_oi_flush else [1.0, 2.0, 3.0]
            out = simulate_m5_1m_fixed(entry_ts, p1, direction, b1m, fser, layer_mults)

            merged.append({
                "sym": sym, "dir": direction,
                "entry_ts": entry_ts, "last_fund_rate": last_fr,
                "oi_chg_1h": oi_chg, "ret_1h": ret_1h,
                "rsi_15m": rsi_val, "adx_4h": adx_val,
                "is_oi_flush": is_oi_flush,
                "out": out,
            })

    merged.sort(key=lambda x: (x["entry_ts"], x["sym"]))
    return merged


# ==============================================================================
# SIMULASI PORTOFOLIO DENGAN KOMITMEN MEMORI KRONOLOGIS (STRICT ZERO LOOK-AHEAD)
# ==============================================================================
def run_sim_memory(signals, specs, start_ms, end_ms, mem_mode="M0",
                   fund_mult=1.0, slippage_taker=0.0002):
    eq, peak, max_dd = INIT_CAP, INIT_CAP, 0.0
    base_cap = INIT_CAP
    vault = 0.0
    trades_log, ret_fracs = [], []
    day_pnl, day_start_eq = {}, {}
    active_pos = []      # list of dict: pending open trades to settle at exit_ts
    sym_busy_until = {}
    memory = F3TradeMemory(mode=mem_mode)

    def flush_closed_until(cur_ts):
        nonlocal eq, peak, max_dd, base_cap, vault
        still_open = []
        closing_now = []
        for pos in active_pos:
            if pos["exit_ts"] <= cur_ts:
                closing_now.append(pos)
            else:
                still_open.append(pos)
        # Urutkan penutupan secara kronologis persis sesuai exit_ts
        closing_now.sort(key=lambda p: p["exit_ts"])
        for pos in closing_now:
            pnl_usd = max(-eq * 0.95, pos["raw_pnl"])
            eq_before = max(0.01, eq)
            eq = max(0.01, eq + pnl_usd)
            eq_ret = max(-0.95, pnl_usd / eq_before)
            ret_fracs.append(eq_ret)

            dk = fmt_date(pos["exit_ts"])
            if dk not in day_start_eq:
                day_start_eq[dk] = eq_before
                day_pnl[dk] = 0.0
            day_pnl[dk] += pnl_usd

            # Commit ke Memori HANYA saat trade sudah benar-benar ditutup!
            pos["pnl_usd"] = pnl_usd
            pos["eq_ret"] = eq_ret
            memory.record_close(pos)

            while eq >= (base_cap + WD_STEP):
                half = WD_STEP * 0.5
                eq -= half
                vault += half
                base_cap += half
                peak = min(peak, eq)

            peak = max(peak, eq)
            max_dd = max(max_dd, (peak - eq) / peak * 100.0)
            trades_log.append(pnl_usd)
        active_pos[:] = still_open

    for sig in signals:
        ts = sig["entry_ts"]
        if ts < start_ms or ts > end_ms:
            continue

        # 1. Selesaikan & masukkan ke memori semua trade yang sudah tutup <= ts
        flush_closed_until(ts)
        if eq < 1.5:
            break

        sym = sig["sym"]
        if sym_busy_until.get(sym, 0) > ts:
            continue
        if len(active_pos) >= MAX_SLOTS:
            continue

        # 2. Filter Inti S4 (Funding Veto) & P2 (OI Falling-Knife Veto > +0.8%)
        direction = sig["dir"]
        last_fr = sig["last_fund_rate"]
        paying_rate = last_fr if direction == "LONG" else -last_fr
        if paying_rate >= FUND_VETO_S4:
            continue

        if sig["oi_chg_1h"] is not None:
            is_knife = (
                (direction == "LONG" and sig["ret_1h"] < 0 and sig["oi_chg_1h"] > OI_VETO_P2)
                or (direction == "SHORT" and sig["ret_1h"] > 0 and sig["oi_chg_1h"] > OI_VETO_P2)
            )
            if is_knife:
                continue

        # 3. Daily Loss Kill-Switch -4%
        day_key = fmt_date(ts)
        if day_key not in day_start_eq:
            day_start_eq[day_key] = eq
            day_pnl[day_key] = 0.0
        if day_pnl[day_key] <= -(day_start_eq[day_key] * DAILY_LOSS_KILL):
            continue

        # 4. Konsultasi Sistem Memori Adaptif (Zero Look-Ahead)
        allow, mem_mult = memory.evaluate(sig, ts)
        if not allow or mem_mult <= 0.0:
            continue

        out = sig["out"]
        scale = min(HYBRID_SCALE_CAP, max(1.0, base_cap / INIT_CAP)) * mem_mult
        sp = specs.get(sym, {"min_qty": 0.001, "qty_step": 0.001, "min_notional": MIN_ORDER_USD, "max_lev": 50})
        px = out["entry_px"]

        if sym in BLUECHIPS:
            base_qty = max(sp["min_qty"], round_step_floor(sp["min_qty"] * scale, sp["qty_step"]))
            if base_qty * px < sp["min_notional"]:
                base_qty = max(sp["min_qty"], round_step_ceil(sp["min_notional"] / px, sp["qty_step"]))
        else:
            target_notional = max(sp["min_notional"], ALT_BASE_USD * scale)
            base_qty = max(sp["min_qty"], round_step_ceil(target_notional / px, sp["qty_step"]))

        total_qty = round_step_floor(base_qty * out["size_mult"], sp["qty_step"])
        notional = total_qty * px
        eff_lev = min(LEVERAGE_F3, sp["max_lev"])
        if notional / float(eff_lev) > eq * 0.85:
            continue

        fee_cost_pct = out["base_fee_rt"] + (out["taker_sides"] * slippage_taker)
        raw_fc = out["real_fund_cost_pct"]
        eff_fc = (raw_fc * fund_mult) if raw_fc > 0 else raw_fc
        net_pct_notional = out["gross_pct"] - fee_cost_pct - eff_fc
        raw_pnl = notional * net_pct_notional

        active_pos.append({
            "sym": sym,
            "dir": direction,
            "entry_ts": ts,
            "exit_ts": out["exit_ts"],
            "raw_pnl": raw_pnl,
            "net_pct_notional": net_pct_notional,
            "hit_sl": out["hit_sl"],
            "adx_4h": sig["adx_4h"],
            "features": memory._build_features(sig),
        })
        sym_busy_until[sym] = out["exit_ts"]

    # Tutup sisa posisi terbuka di akhir rentang pengujian
    flush_closed_until(end_ms + 30 * 86_400_000)

    tot = len(trades_log)
    wins = [x for x in trades_log if x > 0]
    losses = [x for x in trades_log if x <= 0]
    wr = (len(wins) / tot * 100.0) if tot > 0 else 0.0
    gw, gl = sum(wins), abs(sum(losses))
    pf = (gw / gl) if gl > 0 else (99.0 if gw > 0 else 0.0)
    wealth = eq + vault
    growth = (wealth - INIT_CAP) / INIT_CAP * 100.0
    months = max(1.0, (end_ms - start_ms) / (30.4375 * 86_400_000.0))
    worst_day_pct = min(
        ((dp / day_start_eq[dk]) * 100.0 for dk, dp in day_pnl.items() if day_start_eq[dk] > 0),
        default=0.0,
    )

    return {
        "tot": tot, "wr": wr, "pf": pf, "max_dd": max_dd,
        "eq": eq, "base_cap": base_cap, "vault": vault, "wealth": wealth, "growth": growth,
        "avg_usd_mo": (wealth - INIT_CAP) / months,
        "wd_per_yr": vault / max(0.5, months / 12.0),
        "ret_fracs": ret_fracs, "worst_day_pct": worst_day_pct,
        "mem_stats": (memory.stat_cooldown, memory.stat_scaled_dn, memory.stat_scaled_up, memory.stat_skipped),
        "memory_snapshot": memory.to_dict(),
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


def eval_row(label, mode, signals, specs, start_ms, mid_ms, end_ms, fund_mult=1.0, slip=0.0002):
    day_ms = 86_400_000
    roll_win = 90 if SCAN_DAYS >= 365 else 60
    span_roll = max(1, (end_ms - roll_win * day_ms) - start_ms)

    y1 = run_sim_memory(signals, specs, start_ms, mid_ms, mode, fund_mult, slip)
    y2 = run_sim_memory(signals, specs, mid_ms, end_ms, mode, fund_mult, slip)
    r = run_sim_memory(signals, specs, start_ms, end_ms, mode, fund_mult, slip)

    r_gs, r_dds = [], []
    for k in range(12):
        rs = start_ms + int(span_roll * k / 11.0)
        rr = run_sim_memory(signals, specs, rs, min(end_ms, rs + roll_win * day_ms), mode, fund_mult, slip)
        r_gs.append(rr["growth"])
        r_dds.append(rr["max_dd"])
    r_pos = sum(1 for g in r_gs if g > 0)
    r_wdd = max(r_dds) if r_dds else 0.0
    mc = run_mc(r["ret_fracs"], MC_RUNS)

    both_pos = (y1["growth"] > 0 and y2["growth"] > 0)
    is_go = both_pos and r["pf"] >= 1.15 and mc["bt_prob"] >= 85.0 and mc["sh_dd50"] < 5.0 and r["max_dd"] <= 40.0
    verdict = "✅ **GO**" if is_go else ("⚠️ **BATAS**" if (both_pos and r["pf"] >= 1.10) else "❌ **NO-GO**")

    cd_c, dn_c, up_c, sk_c = r["mem_stats"]
    act_str = f"CD:{cd_c} DN:{dn_c} UP:{up_c} SK:{sk_c}"
    row = (
        f"| **{label}** | `{y1['growth']:+.1f}%` / `{y2['growth']:+.1f}%` | "
        f"**`${r['avg_usd_mo']:+.2f}/bln`** (`WD ${r['wd_per_yr']:.0f}/thn`) | "
        f"WD `${r['vault']:.0f}` + Cap `${r['base_cap']:.0f}` → **${r['wealth']:.2f} (`{r['growth']:+.1f}%`)** | "
        f"`{r['tot']}` (`{act_str}`) | "
        f"**{r['wr']:.1f}%** / PF {r['pf']:.2f} / `-{r['max_dd']:.1f}%` | "
        f"`{r['worst_day_pct']:+.1f}%` | `{r_pos}/12` / `-{r_wdd:.1f}%` | "
        f"`{mc['bt_prob']:.1f}%` / **`{mc['sh_dd50']:.1f}%`** | {verdict} |"
    )
    return row, r, r_pos, mc


def build_report(signals, specs, start_ms, end_ms):
    mid_ms = start_ms + (end_ms - start_ms) // 2
    hdr = (
        "| Mode Sistem Memori (`B5+S4+P2`, P6, $60) | Thn 1 / Thn 2 | Avg Profit/Bln (`WD/Thn`) | "
        "WD + Modal Kerja → Total Wealth | Trd (`Aksi Memori`) | WR / PF / MaxDD | Worst Day | "
        "Roll 12x90H (`Pos / WorstDD`) | MC 2000x (`Prob / DD>=50%`) | Verdict |"
    )
    sep = "| :--- | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :---: |"

    lines = [
        f"## 🧠 UJI 1-MENIT {SCAN_DAYS} HARI — SISTEM MEMORI & PEMBELAJARAN ADAPTIF (`F3 COMBO B5+S4+P2`)",
        f"- **Rentang Data:** `{fmt_date(start_ms)}` s/d `{fmt_date(end_ms)}` | **Zero Look-Ahead:** Memori HANYA diperbarui saat posisi tutup (`exit_ts <= current_ts`).",
        "",
        "### 💎 BAGIAN 1: S1 Realistis (Funding Riil Bybit + Slip `0.02%`) — 9 Varian Memori",
        hdr, sep,
    ]

    s1_res = {}
    for lbl, mode in MEMORY_CONFIGS:
        row, res, r_pos, mc = eval_row(lbl, mode, signals, specs, start_ms, mid_ms, end_ms, 1.0, 0.0002)
        lines.append(row)
        s1_res[mode] = (lbl, res, r_pos, mc)

    lines.extend([
        "",
        "### 🔥 BAGIAN 2: Stress-Test S2 (Funding Bayar 2× + Slip `0.05%`) — Seluruh 9 Varian",
        hdr, sep,
    ])

    s2_res = {}
    for lbl, mode in MEMORY_CONFIGS:
        row2, res2, r_pos2, mc2 = eval_row(f"[S2] {lbl}", mode, signals, specs, start_ms, mid_ms, end_ms, 2.0, 0.0005)
        lines.append(row2)
        s2_res[mode] = (lbl, res2, r_pos2, mc2)

    # BAGIAN 3: Audit Anti-Overfitting — Apakah Memori Mengalahkan Champion Statis M0?
    b1 = s1_res["M0"][1]
    b2 = s2_res["M0"][1]
    winners = []
    defensive_winners = []
    for lbl, mode in MEMORY_CONFIGS[1:]:
        r1 = s1_res[mode][1]
        r2 = s2_res[mode][1]
        beats_wealth = (r1["wealth"] > b1["wealth"] and r2["wealth"] > b2["wealth"])
        beats_dd = (r1["max_dd"] <= b1["max_dd"] + 1.0 and r2["max_dd"] <= b2["max_dd"] + 1.0)
        if beats_wealth and beats_dd:
            winners.append((mode, lbl, r1, r2))
        elif r1["pf"] > b1["pf"] and r2["pf"] > b2["pf"] and r1["max_dd"] < b1["max_dd"] and r2["max_dd"] < b2["max_dd"]:
            defensive_winners.append((mode, lbl, r1, r2))

    lines.extend([
        "",
        "### 🧭 BAGIAN 3: Audit Objektif — Apakah Memori Adaptif Layak Masuk Produksi?",
        f"- **Baseline Statis `M0`:** S1 `${b1['avg_usd_mo']:+.2f}/bln` (`PF {b1['pf']:.2f}`, `MaxDD -{b1['max_dd']:.1f}%`) | "
        f"S2 `${b2['avg_usd_mo']:+.2f}/bln` (`PF {b2['pf']:.2f}`, `MaxDD -{b2['max_dd']:.1f}%`)",
    ])
    if winners:
        for mode, lbl, r1, r2 in winners:
            lines.append(
                f"- ✅ **PEMENANG PROFIT + RISIKO (`{mode}`):** S1 `${r1['avg_usd_mo']:+.2f}/bln` (`MaxDD -{r1['max_dd']:.1f}%`) | "
                f"S2 `${r2['avg_usd_mo']:+.2f}/bln` (`MaxDD -{r2['max_dd']:.1f}%`) — **Mengalahkan M0 di kedua skenario.**"
            )
    elif defensive_winners:
        for mode, lbl, r1, r2 in defensive_winners:
            lines.append(
                f"- 🛡️ **UNGGUL DEFENSIF (`{mode}`):** PF & MaxDD lebih baik dari M0 di S1 & S2 (trade-off profit nominal sedikit lebih rendah)."
            )
    else:
        lines.append(
            "- ⚠️ **TIDAK ADA VARIAN MEMORI YANG MENGALAHKAN `M0` SECARA KONSISTEN DI S1 & S2** — "
            "Pertahankan `M0` statis untuk eksekusi, gunakan sistem memori cukup sebagai *shadow-analytics*."
        )

    # BAGIAN 4: Snapshot Memori yang Dipelajari (M5 Bayesian EWMA di akhir 730 hari)
    snap = s1_res["M5"][1]["memory_snapshot"]
    snap_json = json.dumps(snap)
    lines.extend([
        "",
        f"### 💾 BAGIAN 4: Snapshot Memori Terpelajar (`M5` di Akhir {SCAN_DAYS} Hari · Ukuran JSON: `{len(snap_json)} bytes`)",
        "| Kategori Memori | Skor EWMA Net/Notional | Jumlah Observasi (`n`) | Implikasi Lot Adaptif |",
        "| :--- | :---: | :---: | :--- |",
    ])
    for k, v in sorted(snap["ewma_cd"].items(), key=lambda kv: kv[1]["val"], reverse=True):
        val_bp = v["val"] * 10000.0
        tag = "🟢 Kuat (1.0x)" if val_bp >= 12.0 else ("🟡 Netral (0.8–0.95x)" if val_bp >= 5.0 else "🔴 Dingin (0.5–0.75x)")
        lines.append(f"| `{k}` | `{val_bp:+.1f} bp` | `{v['n']}` | {tag} |")
    for k, v in sorted(snap["ewma_adx"].items()):
        val_bp = v["val"] * 10000.0
        lines.append(f"| `Regime {k}` | `{val_bp:+.1f} bp` | `{v['n']}` | Filter ADX 4H |")
    for k, v in sorted(snap["ewma_hour"].items()):
        val_bp = v["val"] * 10000.0
        lines.append(f"| `Sesi {k}` | `{val_bp:+.1f} bp` | `{v['n']}` | Filter Jam UTC |")

    return "\n".join(lines)


def main():
    end_ms = int(time.time() * 1000)
    start_ms = end_ms - SCAN_DAYS * 86_400_000
    warmup_start_ms = start_ms - 14 * 86_400_000

    print(f"🧠 UJI 1-MENIT {SCAN_DAYS} HARI — SISTEM MEMORI ADAPTIF F3 COMBO B5+S4+P2...")
    specs = fetch_specs(P6_SYMBOLS)

    features_by_sym, funding_by_sym, oi_by_sym, ls_by_sym = {}, {}, {}, {}
    for idx, sym in enumerate(P6_SYMBOLS, 1):
        print(f"  ⬇️ Fetch 15m Kline, Funding, OI 1H & LS Ratio [{idx}/{len(P6_SYMBOLS)}]: {sym}...")
        kl = fetch_15m_klines(sym, warmup_start_ms, end_ms)
        if len(kl["t"]) >= 1000:
            features_by_sym[sym] = prepare_symbol_features(kl)
        funding_by_sym[sym] = fetch_funding_history(sym, start_ms, end_ms)
        oi_by_sym[sym] = fetch_open_interest_1h(sym, warmup_start_ms, end_ms)
        ls_by_sym[sym] = fetch_account_ratio_1h(sym, warmup_start_ms, end_ms)

    signals = extract_signals(features_by_sym, funding_by_sym, oi_by_sym, ls_by_sym, start_ms, end_ms)
    print(f"  🎯 Total kandidat entry 1m B5+S4+P2: {len(signals)}")

    report = build_report(signals, specs, start_ms, end_ms)
    print("\n" + report)
    summary_path = os.getenv("GITHUB_STEP_SUMMARY", "").strip()
    if summary_path:
        with open(summary_path, "a", encoding="utf-8") as f:
            f.write(report + "\n")


if __name__ == "__main__":
    main()
