from __future__ import annotations
from zoneinfo import ZoneInfo
import numpy as np
import pandas as pd

NY_TZ = ZoneInfo("America/New_York")
MAX_SL_DOLLARS = 8.00  # Hard cap on stop-loss distance ($8.00 max on XAUUSD)


def _completed(df: pd.DataFrame) -> pd.DataFrame:
    if df is None or len(df) < 5:
        return pd.DataFrame()
    return df.iloc[:-1].copy()


def _compute_atr(df: pd.DataFrame, period: int = 14) -> pd.Series:
    high, low, close = df["high"], df["low"], df["close"]
    prev_close = close.shift(1)
    tr = pd.concat(
        [high - low, (high - prev_close).abs(), (low - prev_close).abs()],
        axis=1,
    ).max(axis=1)
    return tr.rolling(period).mean()


def _find_swings(
    df: pd.DataFrame, left: int = 2, right: int = 2
) -> tuple[
    list[tuple[int, float, pd.Timestamp]],
    list[tuple[int, float, pd.Timestamp]],
]:
    highs, lows = [], []
    h_vals, l_vals = df["high"].values, df["low"].values
    idx_vals = df.index
    for i in range(left, len(df) - right):
        if h_vals[i] == max(h_vals[i - left : i + right + 1]):
            highs.append((i, float(h_vals[i]), idx_vals[i]))
        if l_vals[i] == min(l_vals[i - left : i + right + 1]):
            lows.append((i, float(l_vals[i]), idx_vals[i]))
    return highs, lows

def _classify_htf_regime(
    h4: pd.DataFrame, h1: pd.DataFrame
) -> tuple[str, str, str]:
    h4_c = _completed(h4)
    h1_c = _completed(h1)
    if len(h4_c) < 25 or len(h1_c) < 60:
        return "RANGING", "RANGING", "RANGING"

    h4_hi, h4_lo = _find_swings(h4_c.tail(60), 2, 2)
    h1_hi, h1_lo = _find_swings(h1_c.tail(80), 2, 2)

    h4_ema50 = float(h4_c["close"].ewm(span=50, adjust=False).mean().iloc[-1])
    h4_close = float(h4_c["close"].iloc[-1])
    h4_bull = h4_close > h4_ema50 and (len(h4_lo) < 2 or h4_lo[-1][1] >= h4_lo[-2][1] * 0.998)
    h4_bear = h4_close < h4_ema50 and (len(h4_hi) < 2 or h4_hi[-1][1] <= h4_hi[-2][1] * 1.002)
    h4_state = "BULLISH" if h4_bull else ("BEARISH" if h4_bear else "RANGING")

    h1_ema50 = float(h1_c["close"].ewm(span=50, adjust=False).mean().iloc[-1])
    h1_ema200 = float(h1_c["close"].ewm(span=200, adjust=False).mean().iloc[-1])
    h1_close = float(h1_c["close"].iloc[-1])

    h1_struct_bull = len(h1_hi) >= 2 and len(h1_lo) >= 2 and (
        h1_hi[-1][1] > h1_hi[-2][1] or h1_lo[-1][1] > h1_lo[-2][1]
    )
    h1_struct_bear = len(h1_hi) >= 2 and len(h1_lo) >= 2 and (
        h1_hi[-1][1] < h1_hi[-2][1] or h1_lo[-1][1] < h1_lo[-2][1]
    )

    h1_bull = h1_close > h1_ema50 and (h1_struct_bull or h1_close > h1_ema200)
    h1_bear = h1_close < h1_ema50 and (h1_struct_bear or h1_close < h1_ema200)
    h1_state = "BULLISH" if h1_bull else ("BEARISH" if h1_bear else "RANGING")

    if h4_bull and h1_bull:
        return "BULLISH", h4_state, h1_state
    if h4_bear and h1_bear:
        return "BEARISH", h4_state, h1_state
    return "RANGING", h4_state, h1_state


def _map_liquidity(
    h4: pd.DataFrame, h1: pd.DataFrame, m15: pd.DataFrame
) -> dict[str, list[float]]:
    h1_c = _completed(h1).tail(100)
    m15_c = _completed(m15).tail(160)
    bsl, ssl = [], []

    for df_tf in (_completed(h4).tail(80), h1_c):
        sh, sl = _find_swings(df_tf, 2, 2)
        if sh:
            bsl.extend([p for _, p, _ in sh[-4:]])
        if sl:
            ssl.extend([p for _, p, _ in sl[-4:]])

    if len(m15_c) > 20 and isinstance(m15_c.index, pd.DatetimeIndex):
        idx_ny = (
            m15_c.index.tz_convert(NY_TZ)
            if m15_c.index.tzinfo
            else m15_c.index.tz_localize("UTC").tz_convert(NY_TZ)
        )
        ny_dates = idx_ny.date
        ny_hours = idx_ny.hour
        cur_day = ny_dates[-1]
        prev_days = ny_dates[ny_dates < cur_day]
        if len(prev_days) > 0:
            prev_mask = ny_dates == prev_days[-1]
            bsl.append(float(m15_c["high"].values[prev_mask].max()))
            ssl.append(float(m15_c["low"].values[prev_mask].min()))

        asia_mask = (ny_dates == cur_day) & (ny_hours < 3)
        if asia_mask.any():
            bsl.append(float(m15_c["high"].values[asia_mask].max()))
            ssl.append(float(m15_c["low"].values[asia_mask].min()))

    m15_sh, m15_sl = _find_swings(m15_c.tail(80), 2, 2)
    bsl.extend([p for _, p, _ in m15_sh[-4:]])
    ssl.extend([p for _, p, _ in m15_sl[-4:]])

    return {
        "BSL": sorted(set(round(x, 2) for x in bsl)),
        "SSL": sorted(set(round(x, 2) for x in ssl)),
    }

def _detect_m15_trigger(
    m15: pd.DataFrame, regime: str, liq: dict[str, list[float]]
) -> tuple[str | None, float | None, object]:
    m15_c = _completed(m15).tail(32)
    if len(m15_c) < 12:
        return None, None, None

    recent = m15_c.tail(10)
    last_close = float(recent["close"].iloc[-1])

    # 1. Primary: Liquidity-Sweep Reversal (sweep of SSL/BSL + reclaim close)
    if regime == "BULLISH":
        sweep_low = float(recent["low"].min())
        for lvl in liq["SSL"]:
            if sweep_low < lvl and last_close > lvl:
                return "LBMST_SWEEP_REVERSAL", sweep_low, recent["low"].idxmin()

    elif regime == "BEARISH":
        sweep_high = float(recent["high"].max())
        for lvl in liq["BSL"]:
            if sweep_high > lvl and last_close < lvl:
                return "LBMST_SWEEP_REVERSAL", sweep_high, recent["high"].idxmax()

    # 2. Secondary: Trend Continuation (M15 BOS + pullback toward prior swing)
    sh, sl = _find_swings(m15_c, 2, 2)
    if regime == "BULLISH" and len(sh) >= 2 and len(sl) >= 1:
        if last_close > sh[-2][1] and float(recent["low"].min()) <= sh[-2][1] * 1.0015:
            return "LBMST_CONTINUATION", float(sl[-1][1]), sl[-1][2]
    elif regime == "BEARISH" and len(sl) >= 2 and len(sh) >= 1:
        if last_close < sl[-2][1] and float(recent["high"].max()) >= sl[-2][1] * 0.9985:
            return "LBMST_CONTINUATION", float(sh[-1][1]), sh[-1][2]

    return None, None, None


def _detect_m5_entry(
    m5: pd.DataFrame, direction: str, sweep_extreme: float
) -> dict | None:
    m5_c = _completed(m5).tail(40).copy()
    if len(m5_c) < 20:
        return None

    m5_c["atr"] = _compute_atr(m5_c, 14)
    atr_now = float(m5_c["atr"].iloc[-1])
    if np.isnan(atr_now) or atr_now <= 0:
        return None

    # Scan recent displacement + MSS + FVG within last 12 M5 candles (1 hour window)
    start_idx = max(4, len(m5_c) - 14)
    for idx in range(len(m5_c) - 4, start_idx - 1, -1):
        c1, c2, c3 = m5_c.iloc[idx], m5_c.iloc[idx + 1], m5_c.iloc[idx + 2]
        body = abs(float(c2["close"]) - float(c2["open"]))
        rng = float(c2["high"]) - float(c2["low"])
        c2_atr = float(c2["atr"]) if not np.isnan(c2["atr"]) else atr_now
        if rng <= 0 or body < 0.95 * c2_atr or (body / rng) < 0.55:
            continue

        prior_window = m5_c.iloc[max(0, idx - 6) : idx + 1]
        if direction == "BUY":
            internal_hi = float(prior_window["high"].max())
            if (
                c2["close"] > c2["open"]
                and float(c2["close"]) > internal_hi
                and float(c3["low"]) > float(c1["high"])
            ):
                fvg_lo, fvg_hi = float(c1["high"]), float(c3["low"])
                if (fvg_hi - fvg_lo) < 0.15 * atr_now:
                    continue
                after = m5_c.iloc[idx + 2 :]
                local_lo = float(m5_c.iloc[max(0, idx - 3) : idx + 2]["low"].min())
                # Prefer tight M5 sweep anchor if M15 sweep was > $7.50 away
                anchor_low = (
                    min(sweep_extreme, local_lo)
                    if abs(((fvg_lo + fvg_hi) / 2.0) - min(sweep_extreme, local_lo)) <= 7.50
                    else local_lo
                )
                if after["low"].min() < anchor_low or after["close"].min() < fvg_lo:
                    continue
                # Valid if price retraced into the FVG zone in the last 3 completed M5 bars
                if float(after.tail(3)["low"].min()) <= fvg_hi and float(m5_c["close"].iloc[-1]) >= fvg_lo:
                    mid = round((fvg_lo + fvg_hi) / 2.0, 2)
                    return {"entry": mid, "atr": atr_now, "sweep_anchor": anchor_low}

        elif direction == "SELL":
            internal_lo = float(prior_window["low"].min())
            if (
                c2["close"] < c2["open"]
                and float(c2["close"]) < internal_lo
                and float(c3["high"]) < float(c1["low"])
            ):
                fvg_lo, fvg_hi = float(c3["high"]), float(c1["low"])
                if (fvg_hi - fvg_lo) < 0.15 * atr_now:
                    continue
                after = m5_c.iloc[idx + 2 :]
                local_hi = float(m5_c.iloc[max(0, idx - 3) : idx + 2]["high"].max())
                anchor_high = (
                    max(sweep_extreme, local_hi)
                    if abs(max(sweep_extreme, local_hi) - ((fvg_lo + fvg_hi) / 2.0)) <= 7.50
                    else local_hi
                )
                if after["high"].max() > anchor_high or after["close"].max() > fvg_hi:
                    continue
                if float(after.tail(3)["high"].max()) >= fvg_lo and float(m5_c["close"].iloc[-1]) <= fvg_hi:
                    mid = round((fvg_lo + fvg_hi) / 2.0, 2)
                    return {"entry": mid, "atr": atr_now, "sweep_anchor": anchor_high}
    return None

def _select_discrete_rr(
    direction: str,
    entry: float,
    risk_dist: float,
    min_rr: float,
    liq: dict[str, list[float]],
) -> tuple[float, float]:
    capped_max = max(2, min(int(round(float(min_rr or 2.0))), 5))
    allowed_tiers = list(range(2, capped_max + 1))

    if direction == "BUY":
        opposing = [lvl for lvl in liq["BSL"] if lvl > entry + (2.0 * risk_dist)]
        nearest_liq = min(opposing) if opposing else None
        chosen = allowed_tiers[0]
        for tier in allowed_tiers:
            target = entry + tier * risk_dist
            if nearest_liq is None or target <= nearest_liq * 1.0005:
                chosen = tier
            else:
                break
        return float(chosen), round(entry + chosen * risk_dist, 2)

    opposing = [lvl for lvl in liq["SSL"] if lvl < entry - (2.0 * risk_dist)]
    nearest_liq = max(opposing) if opposing else None
    chosen = allowed_tiers[0]
    for tier in allowed_tiers:
        target = entry - tier * risk_dist
        if nearest_liq is None or target >= nearest_liq * 0.9995:
            chosen = tier
        else:
            break
    return float(chosen), round(entry - chosen * risk_dist, 2)


def evaluate_xauusd_setup(
    m5: pd.DataFrame,
    m15: pd.DataFrame,
    h1: pd.DataFrame,
    h4: pd.DataFrame,
    min_rr: float = 2.0,
) -> dict:
    regime, h4_state, h1_state = _classify_htf_regime(h4, h1)
    if regime == "RANGING":
        return {"signal": None, "stage": "HTF Ranging", "h4": h4_state, "h1": h1_state}

    direction = "BUY" if regime == "BULLISH" else "SELL"
    liq = _map_liquidity(h4, h1, m15)
    setup_model, sweep_lvl, sweep_ts = _detect_m15_trigger(m15, regime, liq)
    if not setup_model or sweep_lvl is None:
        return {
            "signal": None,
            "stage": f"{regime} • Awaiting M15 sweep/BOS",
            "h4": h4_state,
            "h1": h1_state,
        }

    m5_setup = _detect_m5_entry(m5, direction, sweep_lvl)
    if not m5_setup:
        return {
            "signal": None,
            "stage": f"{setup_model} • Awaiting M5 FVG retest",
            "h4": h4_state,
            "h1": h1_state,
        }

    atr_m5 = m5_setup["atr"]
    buffer = round(max(0.20, 0.20 * atr_m5), 2)
    entry = m5_setup["entry"]
    anchor = m5_setup["sweep_anchor"]

    stop_loss = (
        round(anchor - buffer, 2)
        if direction == "BUY"
        else round(anchor + buffer, 2)
    )
    sl_distance = round(abs(entry - stop_loss), 2)
    if sl_distance <= 0.30 or sl_distance > MAX_SL_DOLLARS:
        return {
            "signal": None,
            "stage": f"Rejected SL ${sl_distance:.2f} (max ${MAX_SL_DOLLARS:.2f})",
            "h4": h4_state,
            "h1": h1_state,
        }

    rr_tier, take_profit = _select_discrete_rr(
        direction, entry, sl_distance, min_rr, liq
    )
    return {
        "signal": {
            "direction": direction,
            "entry": entry,
            "sl": stop_loss,
            "tp": take_profit,
            "rr": rr_tier,
            "setup_model": setup_model,
            "sweep_time": str(sweep_ts),
        },
        "stage": f"{setup_model} Ready (SL ${sl_distance:.2f} | 1:{int(rr_tier)})",
        "h4": h4_state,
        "h1": h1_state,
    }

