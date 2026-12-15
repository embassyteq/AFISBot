from __future__ import annotations
from dataclasses import dataclass
from zoneinfo import ZoneInfo
import numpy as np
import pandas as pd

NY_TZ = ZoneInfo("America/New_York")
MIN_SL_DOLLARS = 2.00  # Minimum structural SL floor ($2.00)
MAX_SL_DOLLARS = 8.00  # High-precision structural SL ceiling ($8.00 max)
XAU_EQ_TOLERANCE = 0.85  # Equal high/low clustering tolerance for Gold ($)


@dataclass
class LiquidityLevel:
    price: float
    side: str          # "BSL" or "SSL"
    source: str        # "ASIA", "LONDON", "NEW_YORK", "PREV_DAY", "EQH", "EQL", "SWING"
    session: str       # Session or timeframe tag
    trading_date: str  # YYYY-MM-DD in NY session calendar
    status: str        # "COMPLETED" or "DEVELOPING"
    weight: float      # Relevance weight for candidate ranking
    level_id: str      # Unique identifier for deduplication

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


def _to_ny_index(df: pd.DataFrame) -> pd.DatetimeIndex:
    if df.index.tzinfo is not None:
        return df.index.tz_convert(NY_TZ)
    return df.index.tz_localize("UTC").tz_convert(NY_TZ)


def _classify_market_bias(
    h4: pd.DataFrame, h1: pd.DataFrame
) -> tuple[str, str, str, float]:
    h4_c = _completed(h4)
    h1_c = _completed(h1)
    if len(h4_c) < 25 or len(h1_c) < 60:
        return "RANGING", "RANGING", "RANGING", 0.5

    h4_hi, h4_lo = _find_swings(h4_c.tail(60), 2, 2)
    h1_hi, h1_lo = _find_swings(h1_c.tail(80), 2, 2)

    h4_ema50 = float(h4_c["close"].ewm(span=50, adjust=False).mean().iloc[-1])
    h4_close = float(h4_c["close"].iloc[-1])
    h4_bull = h4_close > h4_ema50 and (
        len(h4_lo) < 2 or h4_lo[-1][1] >= h4_lo[-2][1] * 0.998
    )
    h4_bear = h4_close < h4_ema50 and (
        len(h4_hi) < 2 or h4_hi[-1][1] <= h4_hi[-2][1] * 1.002
    )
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

    rng_hi = float(h1_c["high"].tail(48).max())
    rng_lo = float(h1_c["low"].tail(48).min())
    range_pos = (
        (h1_close - rng_lo) / (rng_hi - rng_lo)
        if rng_hi > rng_lo
        else 0.5
    )

    if h1_bull and h4_state != "BEARISH":
        return "BULLISH", h4_state, h1_state, range_pos
    if h1_bear and h4_state != "BULLISH":
        return "BEARISH", h4_state, h1_state, range_pos
    if h4_bull and h1_state == "RANGING":
        return "BULLISH", h4_state, h1_state, range_pos
    if h4_bear and h1_state == "RANGING":
        return "BEARISH", h4_state, h1_state, range_pos

    return "RANGING", h4_state, h1_state, range_pos

def _active_ny_session(ts_ny: pd.Timestamp) -> str:
    hr = int(ts_ny.hour)
    if hr >= 18 or hr < 3:
        return "ASIA"
    if 3 <= hr < 8:
        return "LONDON"
    if 8 <= hr < 17:
        return "NEW_YORK"
    return "ROLLOVER"


def _track_session_levels(m15_c: pd.DataFrame) -> list[LiquidityLevel]:
    """
    Explicitly tracks Asia (18:00-03:00 NY), London (03:00-08:00 NY),
    New York (08:00-17:00 NY), and Previous Trading Day H/L with DST handling.
    Labels levels COMPLETED vs DEVELOPING so active sessions are never treated as final.
    """
    if len(m15_c) < 10 or not isinstance(m15_c.index, pd.DatetimeIndex):
        return []

    idx_ny = _to_ny_index(m15_c)
    last_ts = idx_ny[-1]
    shifted_days = (idx_ny + pd.Timedelta(hours=6)).strftime("%Y-%m-%d")
    cur_trade_day = shifted_days[-1]

    levels: list[LiquidityLevel] = []

    # 1. Previous Trading Day High & Low (Completed)
    prev_days = sorted(set(d for d in shifted_days if d < cur_trade_day))
    if prev_days:
        prev_day = prev_days[-1]
        p_mask = shifted_days == prev_day
        if p_mask.any():
            pdh = float(m15_c["high"].values[p_mask].max())
            pdl = float(m15_c["low"].values[p_mask].min())
            levels.append(LiquidityLevel(
                pdh, "BSL", "PREV_DAY", "PREV_DAY", prev_day, "COMPLETED", 1.35, f"PDH_{prev_day}"
            ))
            levels.append(LiquidityLevel(
                pdl, "SSL", "PREV_DAY", "PREV_DAY", prev_day, "COMPLETED", 1.35, f"PDL_{prev_day}"
            ))

    # 2. Explicit Session Windows for Current & Most Recent Prior Trading Day
    target_days = ([prev_days[-1]] if prev_days else []) + [cur_trade_day]
    session_specs = [
        ("ASIA", 0, 9, 1.30),       # 18:00 -> 03:00 NY (00:00 -> 09:00 shifted)
        ("LONDON", 9, 14, 1.30),    # 03:00 -> 08:00 NY (09:00 -> 14:00 shifted)
        ("NEW_YORK", 14, 23, 1.25), # 08:00 -> 17:00 NY (14:00 -> 23:00 shifted)
    ]
    shifted_idx = idx_ny + pd.Timedelta(hours=6)
    last_shifted = last_ts + pd.Timedelta(hours=6)

    for t_day in target_days:
        day_mask = shifted_days == t_day
        if not day_mask.any():
            continue
        for sess_name, s_start_hr, s_end_hr, weight in session_specs:
            s_mask = day_mask & (shifted_idx.hour >= s_start_hr) & (shifted_idx.hour < s_end_hr)
            if not s_mask.any():
                continue
            is_completed = (t_day < cur_trade_day) or (int(last_shifted.hour) >= s_end_hr)
            status = "COMPLETED" if is_completed else "DEVELOPING"
            # Avoid carrying stale prior-day intraday sessions once current day's same session is active/done
            if t_day < cur_trade_day and (shifted_days == cur_trade_day).any():
                cur_same = (shifted_days == cur_trade_day) & (shifted_idx.hour >= s_start_hr)
                if cur_same.any() and sess_name != "NEW_YORK":
                    continue

            s_hi = float(m15_c["high"].values[s_mask].max())
            s_lo = float(m15_c["low"].values[s_mask].min())
            levels.append(LiquidityLevel(
                s_hi, "BSL", sess_name, sess_name, t_day, status, weight, f"{sess_name}_H_{t_day}"
            ))
            levels.append(LiquidityLevel(
                s_lo, "SSL", sess_name, sess_name, t_day, status, weight, f"{sess_name}_L_{t_day}"
            ))

    return levels

def _map_liquidity(
    h4: pd.DataFrame, h1: pd.DataFrame, m15: pd.DataFrame
) -> dict[str, object]:
    h4_c = _completed(h4).tail(80)
    h1_c = _completed(h1).tail(100)
    m15_c = _completed(m15).tail(220)

    tagged_levels = _track_session_levels(m15_c)
    raw_bsl = [lv.price for lv in tagged_levels if lv.side == "BSL"]
    raw_ssl = [lv.price for lv in tagged_levels if lv.side == "SSL"]

    for tf_name, df_tf, w in (("H4", h4_c, 1.15), ("H1", h1_c, 1.10)):
        sh, sl = _find_swings(df_tf, 2, 2)
        for _, p, ts in sh[-4:]:
            d_tag = ts.strftime("%Y-%m-%d") if hasattr(ts, "strftime") else "HTF"
            tagged_levels.append(LiquidityLevel(
                p, "BSL", "SWING", tf_name, d_tag, "COMPLETED", w, f"{tf_name}_SH_{p:.4f}_{d_tag}"
            ))
            raw_bsl.append(p)
        for _, p, ts in sl[-4:]:
            d_tag = ts.strftime("%Y-%m-%d") if hasattr(ts, "strftime") else "HTF"
            tagged_levels.append(LiquidityLevel(
                p, "SSL", "SWING", tf_name, d_tag, "COMPLETED", w, f"{tf_name}_SL_{p:.4f}_{d_tag}"
            ))
            raw_ssl.append(p)

    m15_sh, m15_sl = _find_swings(m15_c.tail(80), 2, 2)
    for _, p, ts in m15_sh[-4:]:
        d_tag = ts.strftime("%Y-%m-%d") if hasattr(ts, "strftime") else "M15"
        tagged_levels.append(LiquidityLevel(
            p, "BSL", "SWING", "M15", d_tag, "COMPLETED", 0.95, f"M15_SH_{p:.4f}_{d_tag}"
        ))
        raw_bsl.append(p)
    for _, p, ts in m15_sl[-4:]:
        d_tag = ts.strftime("%Y-%m-%d") if hasattr(ts, "strftime") else "M15"
        tagged_levels.append(LiquidityLevel(
            p, "SSL", "SWING", "M15", d_tag, "COMPLETED", 0.95, f"M15_SL_{p:.4f}_{d_tag}"
        ))
        raw_ssl.append(p)

    # Calibrated Equal-High (EQH) and Equal-Low (EQL) clustering for XAUUSD
    for i in range(1, len(m15_sh)):
        p1, p2 = m15_sh[i - 1][1], m15_sh[i][1]
        if abs(p2 - p1) <= XAU_EQ_TOLERANCE:
            eq_p = max(p1, p2)
            d_tag = m15_sh[i][2].strftime("%Y-%m-%d") if hasattr(m15_sh[i][2], "strftime") else "EQH"
            tagged_levels.append(LiquidityLevel(
                eq_p, "BSL", "EQH", "M15_EQH", d_tag, "COMPLETED", 1.20, f"EQH_{eq_p:.4f}_{d_tag}"
            ))
            raw_bsl.append(eq_p)

    for i in range(1, len(m15_sl)):
        p1, p2 = m15_sl[i - 1][1], m15_sl[i][1]
        if abs(p2 - p1) <= XAU_EQ_TOLERANCE:
            eq_p = min(p1, p2)
            d_tag = m15_sl[i][2].strftime("%Y-%m-%d") if hasattr(m15_sl[i][2], "strftime") else "EQL"
            tagged_levels.append(LiquidityLevel(
                eq_p, "SSL", "EQL", "M15_EQL", d_tag, "COMPLETED", 1.20, f"EQL_{eq_p:.4f}_{d_tag}"
            ))
            raw_ssl.append(eq_p)

    return {
        "LEVELS": tagged_levels,
        "BSL": sorted(set(round(x, 4) for x in raw_bsl)),
        "SSL": sorted(set(round(x, 4) for x in raw_ssl)),
    }

def _has_opposing_room(
    direction: str, ref_price: float, atr_m15: float, liq: dict[str, object]
) -> tuple[bool, float]:
    min_room = max(2.20, 1.50 * atr_m15)
    if direction == "BUY":
        above = [p for p in liq["BSL"] if p > ref_price + 0.50]
        if not above:
            return True, min_room * 2.0
        room = min(above) - ref_price
        return room >= min_room, room

    below = [p for p in liq["SSL"] if p < ref_price - 0.50]
    if not below:
        return True, min_room * 2.0
    room = ref_price - max(below)
    return room >= min_room, room


def _detect_m15_trigger(
    m15: pd.DataFrame,
    bias: str,
    range_pos: float,
    liq: dict[str, object],
) -> tuple[str | None, str | None, float | None, pd.Timestamp | None, str]:
    m15_c = _completed(m15).tail(40).copy()
    if len(m15_c) < 15:
        return None, None, None, None, ""

    m15_c["atr"] = _compute_atr(m15_c, 14)
    atr_m15 = float(m15_c["atr"].iloc[-1])
    if np.isnan(atr_m15) or atr_m15 <= 0:
        atr_m15 = 2.50

    recent = m15_c.tail(8)
    prior_hist = m15_c.iloc[:-8]
    last_bar = recent.iloc[-1]
    last_close = float(last_bar["close"])
    last_ts = recent.index[-1]

    min_penetration = max(0.20, 0.08 * atr_m15)
    candidates: list[tuple[float, str, str, float, pd.Timestamp, str]] = []
    completed_levels = [lv for lv in liq["LEVELS"] if lv.status == "COMPLETED"]

    # 1. Exact-Level Sweep & Reclaim Reversal Candidates
    for lv in completed_levels:
        if lv.side == "SSL" and bias in ("BULLISH", "RANGING") and range_pos <= 0.62:
            # Ensure level was not already swept & closed below earlier
            if not prior_hist.empty and float(prior_hist["close"].min()) < lv.price - min_penetration:
                continue
            swept_bars = recent[recent["low"] <= lv.price - min_penetration]
            if swept_bars.empty or last_close <= lv.price:
                continue
            sweep_extreme = float(swept_bars["low"].min())
            sweep_ts = swept_bars["low"].idxmin()
            # Reclaim must occur on or after the sweep candle
            post_sweep = recent.loc[sweep_ts:]
            reclaim_bars = post_sweep[post_sweep["close"] > lv.price]
            if reclaim_bars.empty:
                continue
            has_room, room = _has_opposing_room("BUY", last_close, atr_m15, liq)
            if not has_room:
                continue
            pen_depth = lv.price - sweep_extreme
            if pen_depth > 2.8 * atr_m15:
                continue  # Full trend breakdown, not a liquidity sweep
            reclaim_strength = (last_close - lv.price) / atr_m15
            bias_bonus = 0.35 if bias == "BULLISH" else 0.0
            score = lv.weight + bias_bonus + min(0.5, reclaim_strength) + min(0.4, room / (4.0 * atr_m15))
            model = f"LBMST_{lv.source}_SWEEP_REVERSAL"
            dedup = f"{lv.level_id}_REV_{sweep_ts.strftime('%Y%m%d')}"
            candidates.append((score, "BUY", model, sweep_extreme, sweep_ts, dedup))

        elif lv.side == "BSL" and bias in ("BEARISH", "RANGING") and range_pos >= 0.38:
            if not prior_hist.empty and float(prior_hist["close"].max()) > lv.price + min_penetration:
                continue
            swept_bars = recent[recent["high"] >= lv.price + min_penetration]
            if swept_bars.empty or last_close >= lv.price:
                continue
            sweep_extreme = float(swept_bars["high"].max())
            sweep_ts = swept_bars["high"].idxmax()
            post_sweep = recent.loc[sweep_ts:]
            reclaim_bars = post_sweep[post_sweep["close"] < lv.price]
            if reclaim_bars.empty:
                continue
            has_room, room = _has_opposing_room("SELL", last_close, atr_m15, liq)
            if not has_room:
                continue
            pen_depth = sweep_extreme - lv.price
            if pen_depth > 2.8 * atr_m15:
                continue
            reclaim_strength = (lv.price - last_close) / atr_m15
            bias_bonus = 0.35 if bias == "BEARISH" else 0.0
            score = lv.weight + bias_bonus + min(0.5, reclaim_strength) + min(0.4, room / (4.0 * atr_m15))
            model = f"LBMST_{lv.source}_SWEEP_REVERSAL"
            dedup = f"{lv.level_id}_REV_{sweep_ts.strftime('%Y%m%d')}"
            candidates.append((score, "SELL", model, sweep_extreme, sweep_ts, dedup))

    # 2. Separate Setup: Session Breakout-and-Retest Continuation (completed session H/L only)
    session_levels = [lv for lv in completed_levels if lv.source in ("ASIA", "LONDON", "NEW_YORK", "PREV_DAY")]
    for lv in session_levels:
        if lv.side == "BSL" and bias == "BULLISH":
            break_bars = recent.iloc[:-1][recent.iloc[:-1]["close"] > lv.price + (0.25 * atr_m15)]
            if not break_bars.empty:
                brk_ts = break_bars.index[0]
                after_brk = recent.loc[brk_ts:].iloc[1:]
                if not after_brk.empty and float(after_brk["low"].min()) <= lv.price + (0.20 * atr_m15) and last_close > lv.price:
                    has_room, room = _has_opposing_room("BUY", last_close, atr_m15, liq)
                    if has_room:
                        retest_low = float(after_brk["low"].min())
                        retest_ts = after_brk["low"].idxmin()
                        score = lv.weight + 0.25 + min(0.4, room / (4.0 * atr_m15))
                        candidates.append((score, "BUY", f"LBMST_{lv.source}_BREAKOUT_RETEST", retest_low, retest_ts, f"{lv.level_id}_BO_{brk_ts.strftime('%Y%m%d')}"))

        elif lv.side == "SSL" and bias == "BEARISH":
            break_bars = recent.iloc[:-1][recent.iloc[:-1]["close"] < lv.price - (0.25 * atr_m15)]
            if not break_bars.empty:
                brk_ts = break_bars.index[0]
                after_brk = recent.loc[brk_ts:].iloc[1:]
                if not after_brk.empty and float(after_brk["high"].max()) >= lv.price - (0.20 * atr_m15) and last_close < lv.price:
                    has_room, room = _has_opposing_room("SELL", last_close, atr_m15, liq)
                    if has_room:
                        retest_high = float(after_brk["high"].max())
                        retest_ts = after_brk["high"].idxmax()
                        score = lv.weight + 0.25 + min(0.4, room / (4.0 * atr_m15))
                        candidates.append((score, "SELL", f"LBMST_{lv.source}_BREAKOUT_RETEST", retest_high, retest_ts, f"{lv.level_id}_BO_{brk_ts.strftime('%Y%m%d')}"))

    # 3. Existing Trend-Continuation BOS + Pullback Model
    sh, sl = _find_swings(m15_c, 2, 2)
    if bias == "BULLISH" and range_pos <= 0.62 and len(sh) >= 2 and len(sl) >= 1:
        if last_close > sh[-2][1] and float(recent["low"].min()) <= sh[-2][1] * 1.0015:
            ts_ref = sl[-1][2]
            day_tag = ts_ref.strftime("%Y%m%d") if hasattr(ts_ref, "strftime") else str(ts_ref)[:10]
            candidates.append((0.95, "BUY", "LBMST_CONTINUATION", float(sl[-1][1]), ts_ref, f"BOS_BUY_{sh[-2][1]:.2f}_{day_tag}"))
    if bias == "BEARISH" and range_pos >= 0.38 and len(sl) >= 2 and len(sh) >= 1:
        if last_close < sl[-2][1] and float(recent["high"].max()) >= sl[-2][1] * 0.9985:
            ts_ref = sh[-1][2]
            day_tag = ts_ref.strftime("%Y%m%d") if hasattr(ts_ref, "strftime") else str(ts_ref)[:10]
            candidates.append((0.95, "SELL", "LBMST_CONTINUATION", float(sh[-1][1]), ts_ref, f"BOS_SELL_{sl[-2][1]:.2f}_{day_tag}"))

    if not candidates:
        return None, None, None, None, ""

    candidates.sort(key=lambda item: item[0], reverse=True)
    _, best_dir, best_model, best_extreme, best_ts, best_dedup = candidates[0]
    return best_dir, best_model, best_extreme, best_ts, best_dedup

def _select_structural_sl(
    direction: str,
    entry: float,
    m15_sweep: float,
    m5_swing: float,
    atr_m5: float,
) -> tuple[float | None, float, str]:
    buf = round(max(0.25, 0.25 * atr_m5), 2)

    if direction == "BUY":
        cand_m15 = round(m15_sweep - buf, 2)
        dist_m15 = round(entry - cand_m15, 2)
        cand_m5 = round(m5_swing - buf, 2)
        dist_m5 = round(entry - cand_m5, 2)

        if 1.35 <= dist_m15 <= MAX_SL_DOLLARS:
            final_dist = max(MIN_SL_DOLLARS, dist_m15)
            return round(entry - final_dist, 2), round(final_dist, 2), "M15_SWEEP"
        if 1.35 <= dist_m5 <= MAX_SL_DOLLARS:
            final_dist = max(MIN_SL_DOLLARS, dist_m5)
            return round(entry - final_dist, 2), round(final_dist, 2), "M5_SWING"
        return None, dist_m5, "OUT_OF_RANGE"

    cand_m15 = round(m15_sweep + buf, 2)
    dist_m15 = round(cand_m15 - entry, 2)
    cand_m5 = round(m5_swing + buf, 2)
    dist_m5 = round(cand_m5 - entry, 2)

    if 1.35 <= dist_m15 <= MAX_SL_DOLLARS:
        final_dist = max(MIN_SL_DOLLARS, dist_m15)
        return round(entry + final_dist, 2), round(final_dist, 2), "M15_SWEEP"
    if 1.35 <= dist_m5 <= MAX_SL_DOLLARS:
        final_dist = max(MIN_SL_DOLLARS, dist_m5)
        return round(entry + final_dist, 2), round(final_dist, 2), "M5_SWING"
    return None, dist_m5, "OUT_OF_RANGE"


def _detect_m5_entry(
    m5: pd.DataFrame,
    direction: str,
    m15_sweep_extreme: float,
    sweep_ts: pd.Timestamp | None = None,
) -> dict | None:
    m5_c = _completed(m5).tail(50).copy()
    if len(m5_c) < 20:
        return None

    m5_c["atr"] = _compute_atr(m5_c, 14)
    atr_now = float(m5_c["atr"].iloc[-1])
    if np.isnan(atr_now) or atr_now <= 0:
        return None

    # Enforce strict chronology: M5 displacement/MSS/FVG must occur AT OR AFTER M15 sweep_ts
    earliest_pos = 4
    if sweep_ts is not None and isinstance(m5_c.index, pd.DatetimeIndex):
        after_sweep = np.where(m5_c.index >= sweep_ts)[0]
        if len(after_sweep) < 4:
            return None
        earliest_pos = max(4, int(after_sweep[0]))

    start_idx = max(earliest_pos, len(m5_c) - 16)
    for idx in range(len(m5_c) - 4, start_idx - 1, -1):
        c1, c2, c3 = m5_c.iloc[idx], m5_c.iloc[idx + 1], m5_c.iloc[idx + 2]
        body = abs(float(c2["close"]) - float(c2["open"]))
        rng = float(c2["high"]) - float(c2["low"])
        c2_atr = float(c2["atr"]) if not np.isnan(c2["atr"]) else atr_now
        if rng <= 0 or body < 1.00 * c2_atr or (body / rng) < 0.56:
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
                if (fvg_hi - fvg_lo) < 0.16 * atr_now:
                    continue
                after = m5_c.iloc[idx + 2 :]
                local_lo = float(m5_c.iloc[max(0, idx - 3) : idx + 2]["low"].min())
                if after["low"].min() < local_lo or after["close"].min() < fvg_lo:
                    continue
                recent_after = after.tail(2)
                has_bull_reject = bool((recent_after["close"] > recent_after["open"]).any())
                if float(after.tail(3)["low"].min()) <= fvg_hi and has_bull_reject:
                    mid = round((fvg_lo + fvg_hi) / 2.0, 2)
                    sl, sl_dist, anchor_src = _select_structural_sl(
                        "BUY", mid, m15_sweep_extreme, local_lo, atr_now
                    )
                    if sl is not None:
                        return {"entry": mid, "sl": sl, "sl_dist": sl_dist, "anchor_src": anchor_src}

        elif direction == "SELL":
            internal_lo = float(prior_window["low"].min())
            if (
                c2["close"] < c2["open"]
                and float(c2["close"]) < internal_lo
                and float(c3["high"]) < float(c1["low"])
            ):
                fvg_lo, fvg_hi = float(c3["high"]), float(c1["low"])
                if (fvg_hi - fvg_lo) < 0.16 * atr_now:
                    continue
                after = m5_c.iloc[idx + 2 :]
                local_hi = float(m5_c.iloc[max(0, idx - 3) : idx + 2]["high"].max())
                if after["high"].max() > local_hi or after["close"].max() > fvg_hi:
                    continue
                recent_after = after.tail(2)
                has_bear_reject = bool((recent_after["close"] < recent_after["open"]).any())
                if float(after.tail(3)["high"].max()) >= fvg_lo and has_bear_reject:
                    mid = round((fvg_lo + fvg_hi) / 2.0, 2)
                    sl, sl_dist, anchor_src = _select_structural_sl(
                        "SELL", mid, m15_sweep_extreme, local_hi, atr_now
                    )
                    if sl is not None:
                        return {"entry": mid, "sl": sl, "sl_dist": sl_dist, "anchor_src": anchor_src}
    return None


def _select_discrete_rr(
    direction: str,
    entry: float,
    risk_dist: float,
    min_rr: float,
    liq: dict[str, object],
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
    bias, h4_state, h1_state, range_pos = _classify_market_bias(h4, h1)
    liq = _map_liquidity(h4, h1, m15)

    direction, setup_model, sweep_lvl, sweep_ts, dedup_tag = _detect_m15_trigger(
        m15, bias, range_pos, liq
    )
    if not direction or not setup_model or sweep_lvl is None:
        return {
            "signal": None,
            "stage": f"H4 {h4_state} / H1 {h1_state} • Awaiting XAUUSD session sweep/retest",
            "h4": h4_state,
            "h1": h1_state,
        }

    m5_setup = _detect_m5_entry(m5, direction, sweep_lvl, sweep_ts=sweep_ts)
    if not m5_setup:
        return {
            "signal": None,
            "stage": f"{setup_model} ({direction}) • Awaiting post-sweep M5 FVG & $2–$8 SL",
            "h4": h4_state,
            "h1": h1_state,
        }

    entry = m5_setup["entry"]
    stop_loss = m5_setup["sl"]
    sl_distance = m5_setup["sl_dist"]
    anchor_src = m5_setup["anchor_src"]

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
            "sweep_time": str(dedup_tag),
        },
        "stage": f"{setup_model} Ready ({anchor_src} SL ${sl_distance:.2f} | 1:{int(rr_tier)})",
        "h4": h4_state,
        "h1": h1_state,
    }
