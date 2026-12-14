import pandas as pd
import numpy as np
from dataclasses import dataclass

@dataclass
class LiquidityPool:
    level: float
    pool_type: str
    timestamp: pd.Timestamp

@dataclass
class FVGZone:
    direction: str
    top: float
    bottom: float
    midpoint: float
    created_at: pd.Timestamp

def compute_indicators(df: pd.DataFrame) -> pd.DataFrame:
    data = df.copy()
    data["ema_50"] = data["close"].ewm(span=50, adjust=False).mean()
    data["ema_200"] = data["close"].ewm(span=200, adjust=False).mean()
    hl = data["high"] - data["low"]
    hc = (data["high"] - data["close"].shift()).abs()
    lc = (data["low"] - data["close"].shift()).abs()
    tr = pd.concat([hl, hc, lc], axis=1).max(axis=1)
    data["atr_14"] = tr.ewm(alpha=1 / 14, adjust=False).mean()
    up = data["high"].diff()
    dn = -data["low"].diff()
    plus_dm = np.where((up > dn) & (up > 0), up, 0.0)
    minus_dm = np.where((dn > up) & (dn > 0), dn, 0.0)
    plus_di = 100 * pd.Series(plus_dm, index=data.index).ewm(alpha=1 / 14, adjust=False).mean() / data["atr_14"]
    minus_di = 100 * pd.Series(minus_dm, index=data.index).ewm(alpha=1 / 14, adjust=False).mean() / data["atr_14"]
    dx = (100 * (plus_di - minus_di).abs() / (plus_di + minus_di)).replace([np.inf, -np.inf], np.nan).fillna(0)
    data["adx_14"] = dx.ewm(alpha=1 / 14, adjust=False).mean()
    data["ema_sep_atr"] = (data["ema_50"] - data["ema_200"]).abs() / data["atr_14"]
    data["ema_50_slope"] = (data["ema_50"] - data["ema_50"].shift(5)) / data["atr_14"]
    return data

def classify_regime(df: pd.DataFrame) -> str:
    if len(df) < 205:
        return "INSUFFICIENT_DATA"
    data = compute_indicators(df)
    latest = data.iloc[-1]
    atr_mean = data["atr_14"].tail(50).mean()
    if latest["atr_14"] > atr_mean * 3.2 or latest["atr_14"] < atr_mean * 0.30:
        return "UNSUITABLE"
    if latest["adx_14"] < 16 or latest["ema_sep_atr"] < 0.35:
        return "RANGING"
    if latest["close"] > latest["ema_50"] > latest["ema_200"] and latest["ema_50_slope"] > 0.08:
        return "BULLISH"
    if latest["close"] < latest["ema_50"] < latest["ema_200"] and latest["ema_50_slope"] < -0.08:
        return "BEARISH"
    return "RANGING"

def find_swings(df: pd.DataFrame, lookback: int = 4):
    highs, lows = [], []
    for i in range(lookback, len(df) - lookback):
        if df["high"].iloc[i] == df["high"].iloc[i - lookback : i + lookback + 1].max():
            highs.append(LiquidityPool(df["high"].iloc[i], "SWING_HIGH", df.index[i]))
        if df["low"].iloc[i] == df["low"].iloc[i - lookback : i + lookback + 1].min():
            lows.append(LiquidityPool(df["low"].iloc[i], "SWING_LOW", df.index[i]))
    return highs, lows

def evaluate_alms_setup(
    m5: pd.DataFrame,
    m15: pd.DataFrame,
    h1: pd.DataFrame,
    h4: pd.DataFrame,
    min_rr: float = 2.0,
    symbol: str = "",
) -> dict:
    from core.gbp_usd import evaluate_gbpusd_setup
    from core.xau_usd import evaluate_xauusd_setup

    sym_up = str(symbol or "").upper().strip()
    if not sym_up and m5 is not None and not m5.empty:
        sym_up = "XAUUSD" if float(m5["close"].iloc[-1]) >= 50.0 else "GBPUSD"

    if "XAU" in sym_up or "GC" in sym_up:
        return evaluate_xauusd_setup(m5, m15, h1, h4, min_rr=min_rr)
    return evaluate_gbpusd_setup(m5, m15, h1, h4, min_rr=min_rr)

def run_mobile_backtest(
    m5: pd.DataFrame,
    m15: pd.DataFrame,
    h1: pd.DataFrame,
    h4: pd.DataFrame,
    risk_pct: float,
    min_rr: float,
    start_bal: float = 10000.0,
    max_daily_trades: int = 5,
    max_open_trades: int = 5,
    daily_loss_limit_pct: float = 100.0,
    symbol: str = "GBPUSD",
    ai_classifier=None,
    cloud=None,
):
    eff_risk_pct = max(0.0, min(50.0, float(risk_pct or 0.0)))
    cap_daily = max(1, min(5, int(max_daily_trades))) if int(max_daily_trades or 0) > 0 else 5
    cap_open = max(1, min(5, int(max_open_trades))) if int(max_open_trades or 0) > 0 else 5
    cap_dd_pct = max(0.0, min(100.0, float(daily_loss_limit_pct or 0.0)))

    balance = start_bal
    trades = []
    open_trades = []
    taken_sweeps = set()
    local_losses: dict = {}

    current_day = None
    day_start_bal = start_bal
    daily_trades_taken = 0
    daily_locked = False

    for i in range(210, len(m15), 6):
        ts = m15.index[i]
        bar = m15.iloc[i]
        bar_day = ts.date() if hasattr(ts, "date") else pd.Timestamp(ts).date()

        if current_day != bar_day:
            current_day = bar_day
            day_start_bal = balance
            daily_trades_taken = 0
            daily_locked = False

        still_open = []
        for tr in open_trades:
            risk_d = tr["risk_dist"]
            if tr["direction"] == "BUY":
                if not tr["be_moved"] and bar["high"] >= tr["entry"] + (1.0 * risk_d):
                    tr["sl"] = tr["entry"] + (0.05 * risk_d)
                    tr["be_moved"] = True
                if bar["high"] >= tr["entry"] + (1.5 * risk_d):
                    trail_sl = bar["high"] - (1.0 * risk_d)
                    if trail_sl > tr["sl"]:
                        tr["sl"] = trail_sl
                        tr["trailed"] = True
                hit_sl = bar["low"] <= tr["sl"]
                hit_tp = bar["high"] >= tr["tp"]
            else:
                if not tr["be_moved"] and bar["low"] <= tr["entry"] - (1.0 * risk_d):
                    tr["sl"] = tr["entry"] - (0.05 * risk_d)
                    tr["be_moved"] = True
                if bar["low"] <= tr["entry"] - (1.5 * risk_d):
                    trail_sl = bar["low"] + (1.0 * risk_d)
                    if trail_sl < tr["sl"]:
                        tr["sl"] = trail_sl
                        tr["trailed"] = True
                hit_sl = bar["high"] >= tr["sl"]
                hit_tp = bar["low"] <= tr["tp"]

            if hit_sl or hit_tp:
                if hit_tp:
                    pnl = tr["risk_amt"] * tr["rr"]
                    res_lbl = "TP"
                elif tr.get("trailed"):
                    locked_r = abs(tr["sl"] - tr["entry"]) / risk_d
                    pnl = tr["risk_amt"] * locked_r
                    res_lbl = "TP"
                elif tr["be_moved"]:
                    pnl = 0.0
                    res_lbl = "BE"
                else:
                    pnl = -tr["risk_amt"]
                    res_lbl = "SL"
                b_key = f"{symbol}|{tr['direction']}|1:{int(tr['rr'])}"
                st = local_losses.setdefault(b_key, {"w": 0, "l": 0})
                if res_lbl == "TP":
                    st["w"] += 1
                elif res_lbl == "SL":
                    st["l"] += 1
                balance += pnl
                tr["exit_time"] = ts
                tr["result"] = res_lbl
                tr["pnl"] = round(pnl, 2)
                tr["balance"] = round(balance, 2)
                trades.append(tr)
            else:
                still_open.append(tr)
        open_trades = still_open

        if cap_dd_pct > 0 and day_start_bal > 0:
            dd_pct = ((day_start_bal - balance) / day_start_bal) * 100.0
            if dd_pct >= cap_dd_pct:
                daily_locked = True

        if (
            eff_risk_pct <= 0
            or daily_locked
            or daily_trades_taken >= cap_daily
            or len(open_trades) >= cap_open
        ):
            continue

        m15_win = m15.iloc[: i + 1].tail(220)
        h1_win = h1.loc[:ts].tail(220)
        h4_win = h4.loc[:ts].tail(220)
        res = evaluate_alms_setup(
            m5.loc[:ts].tail(60), m15_win, h1_win, h4_win, min_rr, symbol=symbol
        )
        if res["signal"]:
            sig = res["signal"]
            raw_sweep = str(sig.get("sweep_time") or "")
            base_sweep = raw_sweep.rsplit("_", 1)[0] if "_" in raw_sweep else raw_sweep
            sweep_key = (base_sweep, sig["direction"], i // 48)
            if sweep_key in taken_sweeps:
                continue

            b_key = f"{symbol}|{sig['direction']}|1:{int(sig['rr'])}"
            st_hist = local_losses.get(b_key, {"w": 0, "l": 0})
            tot_b = st_hist["w"] + st_hist["l"]
            if tot_b >= 2 and (st_hist["l"] / tot_b) >= 0.50:
                continue

            if ai_classifier is not None:
                bar_dt = ts.to_pydatetime() if hasattr(ts, "to_pydatetime") else None
                sc = ai_classifier.score_setup(m15_win, h1_win, h4_win, sig["rr"], bar_time=bar_dt)
                ok_ai, _ = ai_classifier.evaluate_trade_filter(
                    symbol, sig["direction"], sig["rr"], sc["ai_win_prob"],
                    bar_time=bar_dt, sl=sig["sl"], tp=sig["tp"],
                )
                if not ok_ai:
                    continue

            taken_sweeps.add(sweep_key)
            daily_trades_taken += 1
            open_trades.append({
                "entry_time": ts,
                "direction": sig["direction"],
                "entry": sig["entry"],
                "sl": sig["sl"],
                "tp": sig["tp"],
                "rr": sig["rr"],
                "risk_dist": abs(sig["entry"] - sig["sl"]),
                "be_moved": False,
                "trailed": False,
                "risk_amt": balance * (eff_risk_pct / 100.0),
            })

    if trades:
        df_out = pd.DataFrame(trades).sort_values("entry_time").reset_index(drop=True)
        if ai_classifier is not None and hasattr(ai_classifier, "learn_from_backtest"):
            ai_classifier.learn_from_backtest(symbol, df_out, cloud=cloud)
        return df_out, balance
    return pd.DataFrame(trades), balance
