from __future__ import annotations
from dataclasses import dataclass, asdict
from zoneinfo import ZoneInfo
import numpy as np
import pandas as pd

NY_TZ = ZoneInfo("America/New_York")
MAX_SL_DOLLARS = 8.00  # Hard cap on stop-loss distance ($8.00 max on XAUUSD)

@dataclass
class XAUSetupSignal:
    symbol: str
    direction: str          # "BUY" | "SELL"
    setup_model: str        # "LBMST_SWEEP_REVERSAL" | "LBMST_CONTINUATION"
    setup_id: str
    entry_price: float
    stop_loss: float
    take_profit: float
    sl_distance: float      # Always <= $8.00
    rr_tier: int            # Discrete 2..max_rr
    fvg_low: float
    fvg_high: float
    sweep_level: float
    atr_m5: float
    timestamp: str

    def to_dict(self) -> dict:
        return asdict(self)

def _completed(df: pd.DataFrame) -> pd.DataFrame:
    if df is None or len(df) < 5:
        return pd.DataFrame()
    return df.iloc[:-1].copy()

def _compute_atr(df: pd.DataFrame, period: int = 14) -> pd.Series:
    high, low, close = df["High"], df["Low"], df["Close"]
    prev_close = close.shift(1)
    tr = pd.concat([
        high - low,
        (high - prev_close).abs(),
        (low - prev_close).abs()
    ], axis=1).max(axis=1)
    return tr.rolling(period).mean()

def _find_swings(df: pd.DataFrame, left: int = 2, right: int = 2) -> tuple[list[tuple[int, float]], list[tuple[int, float]]]:
    highs, lows = [], []
    h_vals, l_vals = df["High"].values, df["Low"].values
    for i in range(left, len(df) - right):
        if h_vals[i] == max(h_vals[i - left : i + right + 1]):
            highs.append((i, float(h_vals[i])))
        if l_vals[i] == min(l_vals[i - left : i + right + 1]):
            lows.append((i, float(l_vals[i])))
    return highs, lows

def classify_htf_regime(df_h4: pd.DataFrame, df_h1: pd.DataFrame) -> str:
    h4 = _completed(df_h4)
    h1 = _completed(df_h1)
    if len(h4) < 30 or len(h1) < 205:
        return "RANGING"

    h4_hi, h4_lo = _find_swings(h4, 2, 2)
    h1_hi, h1_lo = _find_swings(h1, 2, 2)
    if len(h4_hi) < 2 or len(h4_lo) < 2 or len(h1_hi) < 2 or len(h1_lo) < 2:
        return "RANGING"

    h4_bull = h4_hi[-1][1] > h4_hi[-2][1] and h4_lo[-1][1] > h4_lo[-2][1]
    h4_bear = h4_hi[-1][1] < h4_hi[-2][1] and h4_lo[-1][1] < h4_lo[-2][1]

    h1_bull = h1_hi[-1][1] > h1_hi[-2][1] and h1_lo[-1][1] > h1_lo[-2][1]
    h1_bear = h1_hi[-1][1] < h1_hi[-2][1] and h1_lo[-1][1] < h1_lo[-2][1]

    ema200 = h1["Close"].ewm(span=200, adjust=False).mean().iloc[-1]
    h1_close = float(h1["Close"].iloc[-1])

    if h4_bull and (h1_bull or h1_close > ema200):
        return "BULLISH"
    if h4_bear and (h1_bear or h1_close < ema200):
        return "BEARISH"
    return "RANGING"

def map_liquidity_levels(df_h4: pd.DataFrame, df_h1: pd.DataFrame, df_m15: pd.DataFrame) -> dict[str, list[float]]:
    h1 = _completed(df_h1)
    m15 = _completed(df_m15)
    bsl, ssl = [], []

    for df_tf in (_completed(df_h4), h1):
        sh, sl = _find_swings(df_tf, 2, 2)
        if sh:
            bsl.extend([p for _, p in sh[-3:]])
        if sl:
            ssl.extend([p for _, p in sl[-3:]])

    if len(m15) > 20:
        idx_ny = m15.index.tz_convert(NY_TZ) if m15.index.tzinfo else m15.index.tz_localize("UTC").tz_convert(NY_TZ)
        m15_ny = m15.copy()
        m15_ny["ny_date"] = idx_ny.date
        m15_ny["ny_hour"] = idx_ny.hour
        dates = sorted(m15_ny["ny_date"].unique())

        if len(dates) >= 2:
            prev_day = m15_ny[m15_ny["ny_date"] == dates[-2]]
            bsl.append(float(prev_day["High"].max()))
            ssl.append(float(prev_day["Low"].min()))

        today_asia = m15_ny[(m15_ny["ny_date"] == dates[-1]) & (m15_ny["ny_hour"] < 2)]
        if not today_asia.empty:
            bsl.append(float(today_asia["High"].max()))
            ssl.append(float(today_asia["Low"].min()))

    m15_sh, m15_sl = _find_swings(m15.tail(60), 2, 2)
    for i in range(1, len(m15_sh)):
        if abs(m15_sh[i][1] - m15_sh[i - 1][1]) <= 0.40:
            bsl.append(max(m15_sh[i][1], m15_sh[i - 1][1]))
    for i in range(1, len(m15_sl)):
        if abs(m15_sl[i][1] - m15_sl[i - 1][1]) <= 0.40:
            ssl.append(min(m15_sl[i][1], m15_sl[i - 1][1]))

    return {"BSL": sorted(set(round(x, 2) for x in bsl)), "SSL": sorted(set(round(x, 2) for x in ssl))}

def _detect_m15_trigger(df_m15: pd.DataFrame, regime: str, liq: dict[str, list[float]]) -> tuple[str | None, float | None]:
    m15 = _completed(df_m15).tail(25)
    if len(m15) < 10:
        return None, None

    recent = m15.tail(6)
    last_close = float(recent["Close"].iloc[-1])

    # Primary: Liquidity-Sweep Reversal (returns exact sweep extreme for SL placement)
    if regime == "BULLISH":
        for lvl in liq["SSL"]:
            sweep_low = float(recent["Low"].min())
            if sweep_low < lvl and last_close > lvl:
                return "LBMST_SWEEP_REVERSAL", sweep_low

    elif regime == "BEARISH":
        for lvl in liq["BSL"]:
            sweep_high = float(recent["High"].max())
            if sweep_high > lvl and last_close < lvl:
                return "LBMST_SWEEP_REVERSAL", sweep_high

    # Secondary: Trend Continuation (M15 BOS + retracement into M15 demand/supply)
    sh, sl = _find_swings(m15, 2, 2)
    if regime == "BULLISH" and len(sh) >= 2 and len(sl) >= 1:
        if last_close > sh[-1][1] and float(recent["Low"].min()) <= sh[-2][1]:
            return "LBMST_CONTINUATION", float(sl[-1][1])
    elif regime == "BEARISH" and len(sl) >= 2 and len(sh) >= 1:
        if last_close < sl[-1][1] and float(recent["High"].max()) >= sl[-2][1]:
            return "LBMST_CONTINUATION", float(sh[-1][1])

    return None, None

def _detect_m5_entry(df_m5: pd.DataFrame, direction: str, sweep_extreme: float) -> dict | None:
    m5 = _completed(df_m5).tail(30).copy()
    if len(m5) < 20:
        return None

    m5["atr"] = _compute_atr(m5, 14)
    atr_now = float(m5["atr"].iloc[-1])
    if np.isnan(atr_now) or atr_now <= 0:
        return None

    sh, sl = _find_swings(m5.iloc[:-3], 2, 2)
    if not sh or not sl:
        return None

    for idx in range(len(m5) - 6, len(m5) - 2):
        c1, c2, c3 = m5.iloc[idx], m5.iloc[idx + 1], m5.iloc[idx + 2]
        body = abs(float(c2["Close"]) - float(c2["Open"]))
        rng = float(c2["High"]) - float(c2["Low"])
        if rng <= 0 or body < 1.2 * float(c2["atr"]) or (body / rng) < 0.65:
            continue

        if direction == "BUY":
            if c2["Close"] > c2["Open"] and c2["Close"] > sh[-1][1] and float(c3["Low"]) > float(c1["High"]):
                fvg_lo, fvg_hi = float(c1["High"]), float(c3["Low"])
                if (fvg_hi - fvg_lo) < 0.25 * atr_now:
                    continue
                after = m5.iloc[idx + 2 :]
                # Also capture any M5 local sweep low if tighter/lower than M15 trigger
                anchor_low = min(sweep_extreme, float(m5.iloc[max(0, idx - 2) : idx + 2]["Low"].min()))
                if after["Low"].min() < anchor_low or after["Close"].min() < fvg_lo:
                    continue
                last_bar = m5.iloc[-1]
                if float(last_bar["Low"]) <= fvg_hi and float(last_bar["Close"]) >= fvg_lo:
                    mid = round((fvg_lo + fvg_hi) / 2.0, 2)
                    return {"entry": mid, "fvg_lo": fvg_lo, "fvg_hi": fvg_hi, "atr": atr_now, "sweep_anchor": anchor_low}

        elif direction == "SELL":
            if c2["Close"] < c2["Open"] and c2["Close"] < sl[-1][1] and float(c3["High"]) < float(c1["Low"]):
                fvg_lo, fvg_hi = float(c3["High"]), float(c1["Low"])
                if (fvg_hi - fvg_lo) < 0.25 * atr_now:
                    continue
                after = m5.iloc[idx + 2 :]
                anchor_high = max(sweep_extreme, float(m5.iloc[max(0, idx - 2) : idx + 2]["High"].max()))
                if after["High"].max() > anchor_high or after["Close"].max() > fvg_hi:
                    continue
                last_bar = m5.iloc[-1]
                if float(last_bar["High"]) >= fvg_lo and float(last_bar["Close"]) <= fvg_hi:
                    mid = round((fvg_lo + fvg_hi) / 2.0, 2)
                    return {"entry": mid, "fvg_lo": fvg_lo, "fvg_hi": fvg_hi, "atr": atr_now, "sweep_anchor": anchor_high}
    return None

def _select_discrete_rr(
    direction: str,
    entry: float,
    risk_dist: float,
    max_rr: int,
    liq: dict[str, list[float]],
) -> tuple[int | None, float | None]:
    # Discrete tiers: 1:2 up to 1:selected (max 5), never < 1:2
    capped_max = max(2, min(int(max_rr), 5))
    allowed_tiers = list(range(2, capped_max + 1))

    if direction == "BUY":
        opposing = [lvl for lvl in liq["BSL"] if lvl > entry + (2.0 * risk_dist)]
        nearest_liq = min(opposing) if opposing else None
        chosen_tier = allowed_tiers[0]
        for tier in allowed_tiers:
            target = entry + tier * risk_dist
            if nearest_liq is None or target <= nearest_liq * 1.0005:
                chosen_tier = tier
            else:
                break
        return chosen_tier, round(entry + chosen_tier * risk_dist, 2)

    opposing = [lvl for lvl in liq["SSL"] if lvl < entry - (2.0 * risk_dist)]
    nearest_liq = max(opposing) if opposing else None
    chosen_tier = allowed_tiers[0]
    for tier in allowed_tiers:
        target = entry - tier * risk_dist
        if nearest_liq is None or target >= nearest_liq * 0.9995:
            chosen_tier = tier
        else:
            break
    return chosen_tier, round(entry - chosen_tier * risk_dist, 2)


def evaluate_xauusd_lbmst(
    df_h4: pd.DataFrame,
    df_h1: pd.DataFrame,
    df_m15: pd.DataFrame,
    df_m5: pd.DataFrame,
    max_rr: int = 3,
    max_sl_dollars: float = MAX_SL_DOLLARS,
) -> dict | None:
    m5_done = _completed(df_m5)
    if m5_done.empty:
        return None

    regime = classify_htf_regime(df_h4, df_h1)
    if regime == "RANGING":
        return None

    direction = "BUY" if regime == "BULLISH" else "SELL"
    liq = map_liquidity_levels(df_h4, df_h1, df_m15)
    setup_model, sweep_lvl = _detect_m15_trigger(df_m15, regime, liq)
    if not setup_model or sweep_lvl is None:
        return None

    m5_setup = _detect_m5_entry(df_m5, direction, sweep_lvl)
    if not m5_setup:
        return None

    atr_m5 = m5_setup["atr"]
    buffer = round(max(0.20, 0.25 * atr_m5), 2)
    entry = m5_setup["entry"]
    anchor = m5_setup["sweep_anchor"]

    # Place SL beyond the liquidity sweep extreme + volatility buffer
    stop_loss = round(anchor - buffer, 2) if direction == "BUY" else round(anchor + buffer, 2)
    sl_distance = round(abs(entry - stop_loss), 2)

    # Enforce minimum structural validity (> $0.30) and strict $8.00 max SL hard cap
    hard_cap = min(float(max_sl_dollars), MAX_SL_DOLLARS)
    if sl_distance <= 0.30 or sl_distance > hard_cap:
        return None

    rr_tier, take_profit = _select_discrete_rr(direction, entry, sl_distance, max_rr, liq)
    if rr_tier is None or take_profit is None:
        return None

    last_ts = pd.Timestamp(m5_done.index[-1])
    setup_id = f"XAU_{setup_model}_{direction}_{last_ts.strftime('%Y%m%d%H%M')}"
    signal = XAUSetupSignal(
        symbol="XAUUSD",
        direction=direction,
        setup_model=setup_model,
        setup_id=setup_id,
        entry_price=entry,
        stop_loss=stop_loss,
        take_profit=take_profit,
        sl_distance=sl_distance,
        rr_tier=rr_tier,
        fvg_low=m5_setup["fvg_lo"],
        fvg_high=m5_setup["fvg_hi"],
        sweep_level=round(anchor, 2),
        atr_m5=round(atr_m5, 2),
        timestamp=last_ts.isoformat(),
    )
    return signal.to_dict()

