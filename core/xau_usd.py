import math
import pandas as pd
from core.alms_engine import compute_indicators, classify_regime, find_swings, FVGZone

XAUUSD_BASE_MIN_SL = 3.5   # $3.50 (35 pips) floor SL
XAUUSD_BASE_MAX_SL = 22.0  # $22.00 (220 pips) cap SL

def evaluate_xauusd_setup(
    m5: pd.DataFrame,
    m15: pd.DataFrame,
    h1: pd.DataFrame,
    h4: pd.DataFrame,
    min_rr: float = 2.0,
) -> dict:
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

    recent_m5 = m5.tail(3)
    latest_close = float(recent_m5["close"].iloc[-1])
    entry = fvg.midpoint
    buffer = 0.15 * mss["atr"]
    min_sl_dist = max(XAUUSD_BASE_MIN_SL, 0.5 * mss["atr"])
    max_sl_dist = max(XAUUSD_BASE_MAX_SL, 2.4 * mss["atr"])

    if direction == "BUY":
        touched_mid = any(
            (r["low"] <= fvg.midpoint and r["close"] >= fvg.bottom and r["close"] > r["open"])
            for _, r in recent_m5.iterrows()
        )
        sl = sweep["sweep_extreme"] - buffer
        risk_dist = entry - sl
        fresh_zone = latest_close <= (fvg.top + 0.5 * risk_dist)
        ok = touched_mid and fresh_zone
        if risk_dist > max_sl_dist:
            return {"signal": None, "h4": reg_h4, "h1": reg_h1, "stage": f"{side}: Rejected (SL > Gold max cap)"}
        if 0 < risk_dist < min_sl_dist:
            risk_dist = min_sl_dist
            sl = entry - risk_dist
        valid_targets = sorted([h.level for h in highs if (h.level - entry) >= floor_min_rr * risk_dist]) if risk_dist > 0 else []
        raw_tp = valid_targets[0] if valid_targets else max([h.level for h in highs if h.level > entry], default=0.0)
        reward_dist = raw_tp - entry
    else:
        touched_mid = any(
            (r["high"] >= fvg.midpoint and r["close"] <= fvg.top and r["close"] < r["open"])
            for _, r in recent_m5.iterrows()
        )
        sl = sweep["sweep_extreme"] + buffer
        risk_dist = sl - entry
        fresh_zone = latest_close >= (fvg.bottom - 0.5 * risk_dist)
        ok = touched_mid and fresh_zone
        if risk_dist > max_sl_dist:
            return {"signal": None, "h4": reg_h4, "h1": reg_h1, "stage": f"{side}: Rejected (SL > Gold max cap)"}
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

