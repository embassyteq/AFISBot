import math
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

def evaluate_alms_setup(m5: pd.DataFrame, m15: pd.DataFrame, h1: pd.DataFrame, h4: pd.DataFrame, min_rr: float = 2.0) -> dict:
    max_tier_rr = max(2, min(5, int(math.floor(float(min_rr or 2.0) + 1e-9))))
    floor_min_rr = 2.0
    reg_h4 = classify_regime(h4)
    reg_h1 = classify_regime(h1)
    if reg_h4 == "BULLISH" and reg_h1 in ("BULLISH", "RANGING"):
        direction, side = "BUY", "BULLISH"
    elif reg_h4 == "BEARISH" and reg_h1 in ("BEARISH", "RANGING"):
        direction, side = "SELL", "BEARISH"
    elif reg_h1 == "BULLISH" and reg_h4 != "BEARISH":
        direction, side = "BUY", "BULLISH"
    elif reg_h1 == "BEARISH" and reg_h4 != "BULLISH":
        direction, side = "SELL", "BEARISH"
    else:
        return {"signal": None, "h4": reg_h4, "h1": reg_h1, "stage": "Waiting H4+H1 Alignment"}

    m15_ind = compute_indicators(m15)
    highs, lows = find_swings(m15_ind, lookback=4)
    if len(highs) < 2 or len(lows) < 2:
        return {"signal": None, "h4": reg_h4, "h1": reg_h1, "stage": "Mapping M15 Swings"}

    sweep = None
    pools = lows if side == "BULLISH" else highs
    for pool in reversed(pools):
        for idx, row in m15_ind.tail(20).iterrows():
            if idx <= pool.timestamp:
                continue
            if side == "BULLISH" and row["low"] < pool.level and row["close"] > pool.level:
                sweep = {"swept_level": pool.level, "sweep_extreme": row["low"], "time": idx}
                break
            if side == "BEARISH" and row["high"] > pool.level and row["close"] < pool.level:
                sweep = {"swept_level": pool.level, "sweep_extreme": row["high"], "time": idx}
                break
        if sweep:
            break
    if not sweep:
        return {"signal": None, "h4": reg_h4, "h1": reg_h1, "stage": f"{side}: Scanning Liquidity Sweep"}

    opposing_level = highs[-1].level if side == "BULLISH" else lows[-1].level
    mss = None
    for idx, row in m15_ind.tail(10).iterrows():
        if idx < sweep["time"]:
            continue
        rng = row["high"] - row["low"]
        body = abs(row["close"] - row["open"])
        if rng > 0 and body >= 0.95 * row["atr_14"] and (body / rng) >= 0.52:
            if (side == "BULLISH" and row["close"] > opposing_level) or (side == "BEARISH" and row["close"] < opposing_level):
                mss = {"time": idx, "atr": row["atr_14"]}
                break
    if not mss:
        return {"signal": None, "h4": reg_h4, "h1": reg_h1, "stage": f"{side}: Sweep Found -> Waiting Displacement MSS"}

    fvg = None
    for i in range(len(m15_ind) - 3, max(len(m15_ind) - 12, 1), -1):
        c1, c3 = m15_ind.iloc[i], m15_ind.iloc[i + 2]
        if m15_ind.index[i + 2] < mss["time"]:
            continue
        if side == "BULLISH" and c3["low"] > c1["high"] and (c3["low"] - c1["high"]) >= 0.20 * c3["atr_14"]:
            fvg = FVGZone("BULLISH", c3["low"], c1["high"], (c3["low"] + c1["high"]) / 2, m15_ind.index[i + 2])
            break
        if side == "BEARISH" and c3["high"] < c1["low"] and (c1["low"] - c3["high"]) >= 0.20 * c3["atr_14"]:
            fvg = FVGZone("BEARISH", c1["low"], c3["high"], (c1["low"] + c3["high"]) / 2, m15_ind.index[i + 2])
            break
    if not fvg:
        return {"signal": None, "h4": reg_h4, "h1": reg_h1, "stage": f"{side}: MSS Confirmed -> Waiting FVG"}

    recent_m5 = m5.tail(5)
    entry = fvg.midpoint
    buffer = 0.15 * mss["atr"]
    is_fx = entry < 50.0
    min_sl_dist = 0.0008 if is_fx else max(3.5, 0.5 * mss["atr"])
    max_sl_dist = 0.0028 if is_fx else max(22.0, 2.4 * mss["atr"])

    if direction == "BUY":
        ok = any((r["low"] <= fvg.top and r["close"] >= fvg.bottom and r["close"] > r["open"]) for _, r in recent_m5.iterrows())
        sl = sweep["sweep_extreme"] - buffer
        risk_dist = entry - sl
        if risk_dist > max_sl_dist:
            return {"signal": None, "h4": reg_h4, "h1": reg_h1, "stage": f"{side}: Rejected (SL > max cap)"}
        if 0 < risk_dist < min_sl_dist:
            risk_dist = min_sl_dist
            sl = entry - risk_dist
        valid_targets = sorted([h.level for h in highs if (h.level - entry) >= floor_min_rr * risk_dist]) if risk_dist > 0 else []
        raw_tp = valid_targets[0] if valid_targets else max([h.level for h in highs if h.level > entry], default=0.0)
        reward_dist = raw_tp - entry
    else:
        ok = any((r["high"] >= fvg.bottom and r["close"] <= fvg.top and r["close"] < r["open"]) for _, r in recent_m5.iterrows())
        sl = sweep["sweep_extreme"] + buffer
        risk_dist = sl - entry
        if risk_dist > max_sl_dist:
            return {"signal": None, "h4": reg_h4, "h1": reg_h1, "stage": f"{side}: Rejected (SL > max cap)"}
        if 0 < risk_dist < min_sl_dist:
            risk_dist = min_sl_dist
            sl = entry + risk_dist
        valid_targets = sorted([l.level for l in lows if (entry - l.level) >= floor_min_rr * risk_dist], reverse=True) if risk_dist > 0 else []
        raw_tp = valid_targets[0] if valid_targets else min([l.level for l in lows if l.level < entry], default=0.0)
        reward_dist = entry - raw_tp

    if not ok or risk_dist <= 0 or reward_dist <= 0:
        return {"signal": None, "h4": reg_h4, "h1": reg_h1, "stage": f"{side}: FVG Active -> Waiting M5 50% Retest"}

    raw_rr = reward_dist / risk_dist
    if raw_rr < floor_min_rr:
        return {"signal": None, "h4": reg_h4, "h1": reg_h1, "stage": f"{side}: Rejected (R:R {raw_rr:.2f} < 2.00)"}

    selected_tier_rr = min(max_tier_rr, max(2, int(math.floor(raw_rr + 1e-9))))
    rr = float(selected_tier_rr)
    tp = (entry + rr * risk_dist) if direction == "BUY" else (entry - rr * risk_dist)

    return {
        "signal": {"direction": direction, "entry": entry, "sl": sl, "tp": tp, "rr": rr, "sweep_time": sweep["time"]},
        "h4": reg_h4,
        "h1": reg_h1,
        "stage": f"QUALIFIED {direction} SETUP (1:{selected_tier_rr} R:R)",
    }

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

    for i in range(210, len(m15), 2):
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
                if not tr["be_moved"] and bar["high"] >= tr["entry"] + (1.5 * risk_d):
                    tr["sl"] = tr["entry"]
                    tr["be_moved"] = True
                hit_sl = bar["low"] <= tr["sl"]
                hit_tp = bar["high"] >= tr["tp"]
            else:
                if not tr["be_moved"] and bar["low"] <= tr["entry"] - (1.5 * risk_d):
                    tr["sl"] = tr["entry"]
                    tr["be_moved"] = True
                hit_sl = bar["high"] >= tr["sl"]
                hit_tp = bar["low"] <= tr["tp"]

            if hit_sl or hit_tp:
                if hit_tp:
                    pnl = tr["risk_amt"] * tr["rr"]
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
        res = evaluate_alms_setup(m5.loc[:ts].tail(60), m15_win, h1_win, h4_win, min_rr)
        if res["signal"]:
            sig = res["signal"]
            sweep_key = (sig.get("sweep_time"), sig["direction"])
            if sweep_key in taken_sweeps:
                continue

            b_key = f"{symbol}|{sig['direction']}|1:{int(sig['rr'])}"
            st_hist = local_losses.get(b_key, {"w": 0, "l": 0})
            tot_b = st_hist["w"] + st_hist["l"]
            if tot_b >= 2 and (st_hist["l"] / tot_b) >= 0.65:
                continue

            if ai_classifier is not None:
                bar_dt = ts.to_pydatetime() if hasattr(ts, "to_pydatetime") else None
                sc = ai_classifier.score_setup(m15_win, h1_win, h4_win, sig["rr"], bar_time=bar_dt)
                ok_ai, _ = ai_classifier.evaluate_trade_filter(
                    symbol, sig["direction"], sig["rr"], sc["ai_win_prob"], bar_time=bar_dt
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
                "risk_amt": balance * (eff_risk_pct / 100.0),
            })

    if trades:
        df_out = pd.DataFrame(trades).sort_values("entry_time").reset_index(drop=True)
        return df_out, balance
    return pd.DataFrame(trades), balance

