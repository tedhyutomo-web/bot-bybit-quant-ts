import numpy as np
import pandas as pd

# ==============================================================================
# 1. MODUL TIERED DRAWDOWN BRAKE + RECOVERY UNLOCK (PASANG DI ENGINE V6 ANDA)
# ==============================================================================
class DrawdownBrakeController:
    """
    Mengelola Tiered Drawdown Brake untuk APEX V6 Asli & V6 Recovery Unlock.
    - DD >= 10% : risk 0.70x
    - DD >= 15% : risk 0.50x, max_slot dibatasi 1
    - DD >= 20% : risk 0.35x, max_slot dibatasi 1
    Mode `recovery_unlock=True`:
    - Jika mencetak 2x TP beruntun saat rem aktif, rem dilonggarkan (reset ke normal)
      tanpa harus menunggu ekuitas menembus all-time peak lama.
    """
    def __init__(self, initial_equity, recovery_unlock=False, unlock_tp_streak=2):
        self.peak_equity = float(initial_equity)
        self.recovery_unlock = recovery_unlock
        self.unlock_tp_streak = unlock_tp_streak
        self.tp_streak = 0
        self.unlocked = False

    def update_equity(self, equity):
        if equity > self.peak_equity:
            self.peak_equity = equity
            self.unlocked = False
            self.tp_streak = 0

    def record_trade_result(self, pnl_usd, current_equity):
        self.update_equity(current_equity)
        dd_pct = self.get_drawdown_pct(current_equity)

        if pnl_usd > 0:
            if dd_pct >= 10.0:
                self.tp_streak += 1
                if self.recovery_unlock and self.tp_streak >= self.unlock_tp_streak:
                    self.unlocked = True
                    # Reset referensi peak sementara agar rem melonggar
                    self.peak_equity = current_equity
                    self.tp_streak = 0
        else:
            self.tp_streak = 0
            self.unlocked = False

    def get_drawdown_pct(self, equity):
        if self.peak_equity <= 0:
            return 0.0
        return max(0.0, (self.peak_equity - equity) / self.peak_equity * 100.0)

    def get_limits(self, equity, base_max_slot):
        dd_pct = self.get_drawdown_pct(equity)
        if self.unlocked or dd_pct < 10.0:
            return 1.0, base_max_slot
        if dd_pct >= 20.0:
            return 0.35, 1
        if dd_pct >= 15.0:
            return 0.50, 1
        return 0.70, base_max_slot


# ==============================================================================
# 2. MODUL EXIT T6 (PARTIAL 50% BB EXHAUSTION + RSI HOOK >= +2.5R) & SLOT S1
# ==============================================================================
def cek_exit_t6(pos, row, use_t6=False, gate_r=2.5):
    """
    T6: Kunci 50% profit saat unrealized R >= +2.5R dan muncul sinyal BB Exhaustion + RSI Hook.
    Sisa 50% TETAP memakai SL statis awal (JANGAN geser ke BE) dan ikut flip ST(10, 3.0).
    """
    if not use_t6 or pos.get("partial_done", False):
        return None
    if pos["unrealized_pnl_r"] < gate_r:
        return None

    side = pos["side"]
    if side == "LONG":
        hit = (row["high"] >= row["bb_upper"]) and (row["rsi"] < row["rsi_prev"]) and (row["rsi_prev"] >= 70)
    else:
        hit = (row["low"] <= row["bb_lower"]) and (row["rsi"] > row["rsi_prev"]) and (row["rsi_prev"] <= 30)

    if hit:
        return {"action": "PARTIAL_CLOSE", "ratio": 0.5, "move_sl_to_be": False, "reason": "T6_PARTIAL_50"}
    return None


def hitung_slot_s1(equity, slot_ladder):
    max_slot = slot_ladder[0][1]
    for threshold, slots in slot_ladder:
        if equity >= threshold:
            max_slot = slots
    return max_slot


# ==============================================================================
# 3. WRAPPER ENGINE BACKTEST APEX V6 ANDA (SAMBUNGKAN KE FUNGSI ASLI)
# ==============================================================================
def run_apex_v6_engine(
    start_date,
    end_date,
    initial_equity=14.50,
    leverage=10,
    slot_ladder=None,
    recovery_unlock=False,
    use_t6=False,
):
    """
    Ganti isi fungsi ini dengan panggilan ke fungsi backtest APEX V6 asli Anda.
    Teruskan `DrawdownBrakeController(initial_equity, recovery_unlock=recovery_unlock)`
    dan `cek_exit_t6(pos, row, use_t6=use_t6)` ke dalam loop simulasi trade Anda.

    Wajib mengembalikan dict:
    {
        "trades": int, "wr": float, "pf": float,
        "max_dd": float (negatif, mis. -28.6),
        "avg_giveback": float, "rev_hit": int,
        "final_equity": float, "growth_pct": float,
        "trade_returns_pct": list[float]  # return % per trade terhadap ekuitas saat itu (untuk Monte Carlo)
    }
    """
    raise NotImplementedError("Sambungkan wrapper ini ke fungsi backtest APEX V6 asli Anda.")


# ==============================================================================
# 4. MESIN 4 METODE VALIDASI (OOS/IS, WALK-FORWARD, ROLLING 12BLN, MONTE CARLO)
# ==============================================================================
FULL_START = "2024-12-26"
FULL_END   = "2026-12-16"
OOS_START, OOS_END = "2024-12-26", "2025-12-25"
IS_START,  IS_END  = "2025-12-26", "2026-12-16"

SLOT_S1 = [(0, 2), (30, 3), (50, 4), (75, 5)]

SKENARIO_LIST = [
    {"kode": "V6A-Base", "nama": "V6 Asli + Baseline ST(10,3.0)",       "recovery_unlock": False, "use_t6": False},
    {"kode": "V6A-T6",   "nama": "V6 Asli + T6 Partial 50% (>=2.5R)",   "recovery_unlock": False, "use_t6": True},
    {"kode": "V6U-Base", "nama": "V6 Recovery Unlock + Baseline ST",    "recovery_unlock": True,  "use_t6": False},
    {"kode": "V6U-T6",   "nama": "V6 Recovery Unlock + T6 Partial 50%", "recovery_unlock": True,  "use_t6": True},
]

def buat_wf_kuartalan(start_str=FULL_START, end_str=FULL_END):
    cur = pd.Timestamp(start_str)
    end = pd.Timestamp(end_str)
    windows = []
    while cur + pd.Timedelta(days=80) <= end:
        nxt = min(cur + pd.Timedelta(days=90), end)
        windows.append((cur.strftime("%Y-%m-%d"), nxt.strftime("%Y-%m-%d")))
        cur = nxt + pd.Timedelta(days=1)
    return windows

def buat_rolling_12bln(start_str=FULL_START, end_str=FULL_END, n_win=12):
    start_dt = pd.Timestamp(start_str)
    end_dt = pd.Timestamp(end_str)
    windows = []
    for i in range(n_win):
        w_start = start_dt + pd.DateOffset(months=i)
        w_end = min(w_start + pd.DateOffset(days=360), end_dt)
        if (w_end - w_start).days >= 330:
            windows.append((w_start.strftime("%Y-%m-%d"), w_end.strftime("%Y-%m-%d")))
    return windows

def jalankan_monte_carlo(trade_returns_pct, n_sim=2000, seed=42):
    """Metode 4: Monte Carlo 2.000x (Shuffle 2Thn & Bootstrap 1Thn)."""
    rng = np.random.default_rng(seed)
    rets = np.array(trade_returns_pct, dtype=float) / 100.0
    n_trd = len(rets)
    if n_trd == 0:
        return {"shuf_dd95": 0.0, "shuf_sl95": 0, "boot_prob": 0.0, "boot_p5": 0.0, "boot_med": 0.0, "boot_dd95": 0.0, "prob_dd50": 0.0}

    shuf_dds, shuf_sls = [], []
    boot_growths, boot_dds = [], []
    n_1y = max(1, n_trd // 2)

    for _ in range(n_sim):
        # 1) Shuffle urutan trade (2 tahun)
        perm = rng.permutation(rets)
        eq = np.cumprod(1.0 + perm)
        peak = np.maximum.accumulate(np.insert(eq, 0, 1.0))[1:]
        dd = np.min((eq - peak) / peak) * 100.0
        shuf_dds.append(dd)

        # Hitung max losing streak
        cur_sl = max_sl = 0
        for r in perm:
            if r < 0:
                cur_sl += 1
                if cur_sl > max_sl:
                    max_sl = cur_sl
            else:
                cur_sl = 0
        shuf_sls.append(max_sl)

        # 2) Bootstrap 1 tahun (sampling with replacement)
        sample = rng.choice(rets, size=n_1y, replace=True)
        eq_b = np.cumprod(1.0 + sample)
        peak_b = np.maximum.accumulate(np.insert(eq_b, 0, 1.0))[1:]
        boot_growths.append((eq_b[-1] - 1.0) * 100.0)
        boot_dds.append(np.min((eq_b - peak_b) / peak_b) * 100.0)

    return {
        "shuf_dd95": float(np.percentile(shuf_dds, 5)),
        "shuf_sl95": int(np.percentile(shuf_sls, 95)),
        "boot_prob": float(np.mean(np.array(boot_growths) > 0) * 100.0),
        "boot_p5":   float(np.percentile(boot_growths, 5)),
        "boot_med":  float(np.median(boot_growths)),
        "boot_dd95": float(np.percentile(boot_dds, 5)),
        "prob_dd50": float(np.mean(np.array(boot_dds) <= -50.0) * 100.0),
    }

def uji_satu_modal(initial_equity):
    wf_wins = buat_wf_kuartalan()
    roll_wins = buat_rolling_12bln()
    hasil_semua = []

    for cfg in SKENARIO_LIST:
        common = dict(
            initial_equity=initial_equity,
            leverage=10,
            slot_ladder=SLOT_S1,
            recovery_unlock=cfg["recovery_unlock"],
            use_t6=cfg["use_t6"],
        )
        full = run_apex_v6_engine(FULL_START, FULL_END, **common)
        oos  = run_apex_v6_engine(OOS_START,  OOS_END,  **common)
        ins  = run_apex_v6_engine(IS_START,   IS_END,   **common)

        wf_g = [run_apex_v6_engine(s, e, **common)["growth_pct"] for s, e in wf_wins]
        wf_hijau = sum(1 for g in wf_g if g > 0)
        wf_avg = float(np.mean(wf_g)) if wf_g else 0.0

        r_res = [run_apex_v6_engine(s, e, **common) for s, e in roll_wins]
        roll_pos = sum(1 for r in r_res if r["growth_pct"] > 0)
        roll_med = float(np.median([r["growth_pct"] for r in r_res])) if r_res else 0.0
        worst_dd = float(min([r["max_dd"] for r in r_res])) if r_res else 0.0

        mc = jalankan_monte_carlo(full.get("trade_returns_pct", []), n_sim=2000)

        hasil_semua.append({
            "cfg": cfg, "full": full, "oos": oos["growth_pct"], "is": ins["growth_pct"],
            "wf_hijau": wf_hijau, "wf_total": len(wf_wins), "wf_avg": wf_avg,
            "roll_pos": roll_pos, "roll_total": len(roll_wins), "roll_med": roll_med,
            "worst_dd": worst_dd, "mc": mc,
        })

    # --- CETAK TABEL UTAMA ---
    print(f"\n### MODAL AWAL `${initial_equity:.2f}` (Slot S1: `2->3@$30->4@$50->5@$75` | Lev `10x`)")
    print("| Skenario | Trd / WR / PF | Giveback / Hit | Thn 1 OOS | Thn 2 IS | Full 2Thn (Saldo / Growth) | Max DD | Walk-Forward | Rolling 12Bln (Pos / Med / WorstDD) |")
    print("| :--- | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :---: |")
    for r in hasil_semua:
        f = r["full"]
        print(
            f"| **{r['cfg']['kode']} ({r['cfg']['nama']})** | {f['trades']} / {f['wr']:.1f}% / **{f['pf']:.2f}** | "
            f"`{f['avg_giveback']:.1f}%` / `{f['rev_hit']}x` | {r['oos']:+.1f}% | {r['is']:+.1f}% | "
            f"**${f['final_equity']:.2f} ({f['growth_pct']:+.1f}%)** | {f['max_dd']:.1f}% | "
            f"`{r['wf_hijau']}/{r['wf_total']}` (`{r['wf_avg']:+.1f}%`) | "
            f"`{r['roll_pos']}/{r['roll_total']}` / **{r['roll_med']:+.1f}%** / `{r['worst_dd']:.1f}%` |"
        )

    # --- CETAK TABEL MONTE CARLO 2.000x ---
    print(f"\n#### Metode 4 – Monte Carlo `2,000x` (Modal `${initial_equity:.2f}`)")
    print("| Skenario | Shuffle DD P95 | Shuffle SL P95 | Boot 1Thn Prob Profit | Boot 1Thn P5 (Worst 5%) | Boot 1Thn Median (P50) | Boot DD P95 | Prob DD>=50% |")
    print("| :--- | :---: | :---: | :---: | :---: | :---: | :---: | :---: |")
    for r in hasil_semua:
        m = r["mc"]
        print(
            f"| **{r['cfg']['kode']}** | {m['shuf_dd95']:.1f}% | {m['shuf_sl95']}x | **{m['boot_prob']:.1f}%** | "
            f"{m['boot_p5']:+.1f}% | **{m['boot_med']:+.1f}%** | {m['boot_dd95']:.1f}% | {m['prob_dd50']:.1f}% |"
        )

if __name__ == "__main__":
    print(f"## 🧪 KOMPARASI FINAL 4 METODE: APEX V6 ASLI vs APEX V6 RECOVERY UNLOCK (`{FULL_START}` s/d `{FULL_END}`)")
    for modal in [14.50, 50.00, 100.00]:
        uji_satu_modal(modal)
