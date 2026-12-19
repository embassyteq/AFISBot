from __future__ import annotations
from dataclasses import dataclass
import math
from zoneinfo import ZoneInfo
import numpy as np
import pandas as pd

NY_TZ = ZoneInfo("America/New_York")
MIN_SL_DOLLARS = 1.80    # Minimum structural SL floor ($1.80)
MAX_SL_DOLLARS = 5.50    # Tight high-precision structural SL ceiling ($5.50 max)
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

def _active_ny_session(ts: pd.Timestamp) -> str:
    t_ny = ts.tz_convert(NY_TZ) if ts.tzinfo is not None else ts.tz_localize("UTC").tz_convert(NY_TZ)
    hr = int(t_ny.hour)
    if hr >= 18 or hr < 3:
        return "ASIA"
    if 3 <= hr < 8:
        return "LONDON"
    if 8 <= hr < 17:
        return "NEW_YORK"
    return "ROLLOVER"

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
    h4_bull = (
        h4_close > h4_ema50 and len(h4_hi) >= 2 and len(h4_lo) >= 2
        and h4_hi[-1][1] > h4_hi[-2][1]
        and h4_lo[-1][1] > h4_lo[-2][1]
    )
    h4_bear = (
        h4_close < h4_ema50 and len(h4_hi) >= 2 and len(h4_lo) >= 2
        and h4_hi[-1][1] < h4_hi[-2][1]
        and h4_lo[-1][1] < h4_lo[-2][1]
    )
    h4_state = "BULLISH" if h4_bull else ("BEARISH" if h4_bear else "RANGING")

    h1_ema50 = float(h1_c["close"].ewm(span=50, adjust=False).mean().iloc[-1])
    h1_ema200 = float(h1_c["close"].ewm(span=200, adjust=False).mean().iloc[-1])
    h1_close = float(h1_c["close"].iloc[-1])

    h1_struct_bull = (
        len(h1_hi) >= 2 and len(h1_lo) >= 2
        and h1_hi[-1][1] > h1_hi[-2][1]
        and h1_lo[-1][1] > h1_lo[-2][1]
    )
    h1_struct_bear = (
        len(h1_hi) >= 2 and len(h1_lo) >= 2
        and h1_hi[-1][1] < h1_hi[-2][1]
        and h1_lo[-1][1] < h1_lo[-2][1]
    )

    h1_bull = h1_close > h1_ema50 and h1_close > h1_ema200 and h1_struct_bull
    h1_bear = h1_close < h1_ema50 and h1_close < h1_ema200 and h1_struct_bear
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

def _track_session_levels(m15_c: pd.DataFrame) -> list[LiquidityLevel]:
    if len(m15_c) < 10 or not isinstance(m15_c.index, pd.DatetimeIndex):
        return []

    idx_ny = _to_ny_index(m15_c)
    last_ts = idx_ny[-1]
    shifted_days = (idx_ny + pd.Timedelta(hours=6)).strftime("%Y-%m-%d")
    cur_trade_day = shifted_days[-1]
    levels: list[LiquidityLevel] = []

    prev_days = sorted(set(d for d in shifted_days if d < cur_trade_day))
    if prev_days:
        prev_day = prev_days[-1]
        p_mask = shifted_days == prev_day
        if p_mask.any():
            levels.append(LiquidityLevel(
                float(m15_c["high"].values[p_mask].max()), "BSL", "PREV_DAY", "PREV_DAY", prev_day, "COMPLETED", 1.35, f"PDH_{prev_day}"
            ))
            levels.append(LiquidityLevel(
                float(m15_c["low"].values[p_mask].min()), "SSL", "PREV_DAY", "PREV_DAY", prev_day, "COMPLETED", 1.35, f"PDL_{prev_day}"
            ))

    target_days = ([prev_days[-1]] if prev_days else []) + [cur_trade_day]
    session_specs = [
        ("ASIA", 0, 9, 1.30),
        ("LONDON", 9, 14, 1.30),
        ("NEW_YORK", 14, 23, 1.25),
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
            if t_day < cur_trade_day and (shifted_days == cur_trade_day).any():
                cur_same = (shifted_days == cur_trade_day) & (shifted_idx.hour >= s_start_hr)
                if cur_same.any() and sess_name != "NEW_YORK":
                    continue

            levels.append(LiquidityLevel(
                float(m15_c["high"].values[s_mask].max()), "BSL", sess_name, sess_name, t_day, status, weight, f"{sess_name}_H_{t_day}"
            ))
            levels.append(LiquidityLevel(
                float(m15_c["low"].values[s_mask].min()), "SSL", sess_name, sess_name, t_day, status, weight, f"{sess_name}_L_{t_day}"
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
            return False, 0.0
        room = min(above) - ref_price
        return room >= min_room, room

    below = [p for p in liq["SSL"] if p < ref_price - 0.50]
    if not below:
        return False, 0.0
    room = ref_price - max(below)
    return room >= min_room, room

def _detect_m15_trigger(
    m15: pd.DataFrame,
    bias: str,
    range_pos: float,
    liq: dict[str, object],
) -> tuple[str | None, str | None, float | None, pd.Timestamp | None, pd.Timestamp | None, str, float]:
    m15_c = _completed(m15).tail(40).copy()
    if len(m15_c) < 15:
        return None, None, None, None, None, "", 0.0

    m15_c["atr"] = _compute_atr(m15_c, 14)
    atr_m15 = float(m15_c["atr"].iloc[-1])
    if not np.isfinite(atr_m15) or atr_m15 <= 0:
        return None, None, None, None, None, "", 0.0

    recent = m15_c.tail(8)
    prior_hist = m15_c.iloc[:-8]
    last_close = float(recent["close"].iloc[-1])
    min_penetration = max(0.20, 0.08 * atr_m15)
    candidates: list[tuple[float, str, str, float, pd.Timestamp, pd.Timestamp, str, float]] = []
    completed_levels = [lv for lv in liq["LEVELS"] if lv.status == "COMPLETED"]

    for lv in completed_levels:
        if lv.side == "SSL" and bias in ("BULLISH", "RANGING") and range_pos <= 0.62:
            if not prior_hist.empty and float(prior_hist["close"].min()) < lv.price - min_penetration:
                continue
            swept_bars = recent[recent["low"] <= lv.price - min_penetration]
            if swept_bars.empty or last_close <= lv.price:
                continue
            sweep_extreme = float(swept_bars["low"].min())
            sweep_ts = swept_bars["low"].idxmin()
            reclaim_rows = recent.loc[sweep_ts:][recent.loc[sweep_ts:]["close"] > lv.price]
            if reclaim_rows.empty:
                continue
            trigger_ts = pd.Timestamp(reclaim_rows.index[0]) + pd.Timedelta(minutes=15)
            has_room, room = _has_opposing_room("BUY", last_close, atr_m15, liq)
            if not has_room or (lv.price - sweep_extreme) > 2.8 * atr_m15:
                continue
            score = lv.weight + (0.35 if bias == "BULLISH" else 0.0) + min(0.5, (last_close - lv.price) / atr_m15) + min(0.4, room / (4.0 * atr_m15))
            candidates.append((score, "BUY", f"LBMST_{lv.source}_SWEEP_REVERSAL", sweep_extreme, sweep_ts, trigger_ts, f"{lv.level_id}_REV_{sweep_ts.strftime('%Y%m%d')}", lv.price))

        elif lv.side == "BSL" and bias in ("BEARISH", "RANGING") and range_pos >= 0.38:
            if not prior_hist.empty and float(prior_hist["close"].max()) > lv.price + min_penetration:
                continue
            swept_bars = recent[recent["high"] >= lv.price + min_penetration]
            if swept_bars.empty or last_close >= lv.price:
                continue
            sweep_extreme = float(swept_bars["high"].max())
            sweep_ts = swept_bars["high"].idxmax()
            reclaim_rows = recent.loc[sweep_ts:][recent.loc[sweep_ts:]["close"] < lv.price]
            if reclaim_rows.empty:
                continue
            trigger_ts = pd.Timestamp(reclaim_rows.index[0]) + pd.Timedelta(minutes=15)
            has_room, room = _has_opposing_room("SELL", last_close, atr_m15, liq)
            if not has_room or (sweep_extreme - lv.price) > 2.8 * atr_m15:
                continue
            score = lv.weight + (0.35 if bias == "BEARISH" else 0.0) + min(0.5, (lv.price - last_close) / atr_m15) + min(0.4, room / (4.0 * atr_m15))
            candidates.append((score, "SELL", f"LBMST_{lv.source}_SWEEP_REVERSAL", sweep_extreme, sweep_ts, trigger_ts, f"{lv.level_id}_REV_{sweep_ts.strftime('%Y%m%d')}", lv.price))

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
                        event_ts = pd.Timestamp(m15_c.index[-1])
                        trigger_ts = event_ts + pd.Timedelta(minutes=15)
                        candidates.append((lv.weight + 0.25 + min(0.4, room / (4.0 * atr_m15)), "BUY", f"LBMST_{lv.source}_BREAKOUT_RETEST", float(after_brk["low"].min()), event_ts, trigger_ts, f"{lv.level_id}_BO_{event_ts.strftime('%Y%m%d')}", lv.price))

        elif lv.side == "SSL" and bias == "BEARISH":
            break_bars = recent.iloc[:-1][recent.iloc[:-1]["close"] < lv.price - (0.25 * atr_m15)]
            if not break_bars.empty:
                brk_ts = break_bars.index[0]
                after_brk = recent.loc[brk_ts:].iloc[1:]
                if not after_brk.empty and float(after_brk["high"].max()) >= lv.price - (0.20 * atr_m15) and last_close < lv.price:
                    has_room, room = _has_opposing_room("SELL", last_close, atr_m15, liq)
                    if has_room:
                        event_ts = pd.Timestamp(m15_c.index[-1])
                        trigger_ts = event_ts + pd.Timedelta(minutes=15)
                        candidates.append((lv.weight + 0.25 + min(0.4, room / (4.0 * atr_m15)), "SELL", f"LBMST_{lv.source}_BREAKOUT_RETEST", float(after_brk["high"].max()), event_ts, trigger_ts, f"{lv.level_id}_BO_{event_ts.strftime('%Y%m%d')}", lv.price))

    sh, sl = _find_swings(m15_c, 2, 2)
    if bias == "BULLISH" and range_pos <= 0.62 and len(sh) >= 2 and len(sl) >= 1:
        if last_close > sh[-2][1] and float(recent["low"].min()) <= sh[-2][1] * 1.0015:
            event_ts = pd.Timestamp(m15_c.index[-1])
            trigger_ts = event_ts + pd.Timedelta(minutes=15)
            day_tag = event_ts.strftime("%Y%m%d")
            candidates.append((0.95, "BUY", "LBMST_CONTINUATION", float(sl[-1][1]), event_ts, trigger_ts, f"BOS_BUY_{sh[-2][1]:.2f}_{day_tag}", sh[-2][1]))
    if bias == "BEARISH" and range_pos >= 0.38 and len(sl) >= 2 and len(sh) >= 1:
        if last_close < sl[-2][1] and float(recent["high"].max()) >= sl[-2][1] * 0.9985:
            event_ts = pd.Timestamp(m15_c.index[-1])
            trigger_ts = event_ts + pd.Timedelta(minutes=15)
            day_tag = event_ts.strftime("%Y%m%d")
            candidates.append((0.95, "SELL", "LBMST_CONTINUATION", float(sh[-1][1]), event_ts, trigger_ts, f"BOS_SELL_{sl[-2][1]:.2f}_{day_tag}", sl[-2][1]))

    if not candidates:
        return None, None, None, None, None, "", 0.0

    candidates.sort(key=lambda item: item[0], reverse=True)
    _, best_dir, best_model, best_extreme, best_ts, best_dedup, best_lvl = candidates[0]
    event_stamp = best_ts.strftime("%Y%m%dT%H%M%S") if hasattr(best_ts, "strftime") else str(best_ts).replace(" ", "T")[:19]
    event_id = f"{best_dedup}_{event_stamp}"
    return best_dir, best_model, best_extreme, best_ts, event_id, best_lvl

def _select_structural_sl(direction: str, entry: float, m15_sweep: float, m5_swing: float, atr_m5: float) -> tuple[float | None, float, str]:
    buf = round(max(0.20, 0.18 * atr_m5), 2)
    if direction == "BUY":
        cand_m5, cand_m15 = round(m5_swing - buf, 2), round(m15_sweep - buf, 2)
        dist_m5, dist_m15 = round(entry - cand_m5, 2), round(entry - cand_m15, 2)
        if 1.20 <= dist_m5 <= MAX_SL_DOLLARS:
            fd = max(MIN_SL_DOLLARS, dist_m5)
            return round(entry - fd, 2), round(fd, 2), "M5_SWING"
        if 1.20 <= dist_m15 <= MAX_SL_DOLLARS:
            fd = max(MIN_SL_DOLLARS, dist_m15)
            return round(entry - fd, 2), round(fd, 2), "M15_SWEEP"
        return None, dist_m5, "OUT_OF_RANGE"
    cand_m5, cand_m15 = round(m5_swing + buf, 2), round(m15_sweep + buf, 2)
    dist_m5, dist_m15 = round(cand_m5 - entry, 2), round(cand_m15 - entry, 2)
    if 1.20 <= dist_m5 <= MAX_SL_DOLLARS:
        fd = max(MIN_SL_DOLLARS, dist_m5)
        return round(entry + fd, 2), round(fd, 2), "M5_SWING"
    if 1.20 <= dist_m15 <= MAX_SL_DOLLARS:
        fd = max(MIN_SL_DOLLARS, dist_m15)
        return round(entry + fd, 2), round(fd, 2), "M15_SWEEP"
    return None, dist_m5, "OUT_OF_RANGE"

def _detect_m5_entry(m5: pd.DataFrame, direction: str, m15_sweep_extreme: float, trigger_ts: pd.Timestamp | None = None) -> dict | None:
    m5_c = _completed(m5).tail(60).copy()
    if len(m5_c) < 20:
        return None
    m5_c["atr"] = _compute_atr(m5_c, 14)
    atr_now = float(m5_c["atr"].iloc[-1])
    if not np.isfinite(atr_now) or atr_now <= 0:
        return None

    earliest_pos = 4
    if trigger_ts is not None and isinstance(m5_c.index, pd.DatetimeIndex):
        after_trigger = np.where(m5_c.index >= trigger_ts)[0]
        if len(after_trigger) == 0:
            return None
        earliest_pos = max(4, int(after_trigger[0]))

    # The current last completed M5 candle must itself be the retest/rejection.
    retest_pos = len(m5_c) - 1
    for idx in range(retest_pos - 3, max(earliest_pos, retest_pos - 7) - 1, -1):
        c1, c2, c3 = m5_c.iloc[idx], m5_c.iloc[idx + 1], m5_c.iloc[idx + 2]
        body = abs(float(c2["close"]) - float(c2["open"]))
        candle_range = float(c2["high"]) - float(c2["low"])
        c2_atr = float(c2["atr"])
        if not np.isfinite(c2_atr) or c2_atr <= 0 or candle_range <= 0:
            continue
        if body < 1.00 * c2_atr or (body / candle_range) < 0.56:
            continue
        prior_window = m5_c.iloc[max(0, idx - 6):idx + 1]
        post_fvg = m5_c.iloc[idx + 3:]
        if post_fvg.empty or len(post_fvg) > 5 or post_fvg.index[-1] != m5_c.index[-1]:
            continue

        if direction == "BUY":
            if not (c2["close"] > c2["open"] and float(c2["close"]) > float(prior_window["high"].max()) and float(c3["low"]) > float(c1["high"])):
                continue
            fvg_lo, fvg_hi = float(c1["high"]), float(c3["low"])
            if fvg_hi - fvg_lo < 0.16 * atr_now:
                continue
            local_lo = float(m5_c.iloc[max(0, idx - 3):idx + 2]["low"].min())
            # Reject if the FVG or structural invalidation was breached before confirmation.
            if float(post_fvg["low"].min()) < local_lo or float(post_fvg["close"].min()) < fvg_lo:
                continue
            retest = post_fvg.iloc[-1]
            if not (float(retest["low"]) <= fvg_hi and float(retest["low"]) >= local_lo and float(retest["close"]) > float(retest["open"]) and float(retest["close"]) >= fvg_lo):
                continue
            mid = round((fvg_lo + fvg_hi) / 2.0, 2)
            sl, sl_dist, anchor_src = _select_structural_sl("BUY", mid, m15_sweep_extreme, local_lo, atr_now)
            if sl is not None:
                return {"entry": mid, "sl": sl, "sl_dist": sl_dist, "anchor_src": anchor_src, "fvg_zone": f"{fvg_lo:.2f}-{fvg_hi:.2f}", "fvg_width_atr": round((fvg_hi - fvg_lo) / atr_now, 4), "displacement_atr": round(body / c2_atr, 4), "stop_anchor": anchor_src, "retest_time": str(retest.name)}

        elif direction == "SELL":
            if not (c2["close"] < c2["open"] and float(c2["close"]) < float(prior_window["low"].min()) and float(c3["high"]) < float(c1["low"])):
                continue
            fvg_lo, fvg_hi = float(c3["high"]), float(c1["low"])
            if fvg_hi - fvg_lo < 0.16 * atr_now:
                continue
            local_hi = float(m5_c.iloc[max(0, idx - 3):idx + 2]["high"].max())
            if float(post_fvg["high"].max()) > local_hi or float(post_fvg["close"].max()) > fvg_hi:
                continue
            retest = post_fvg.iloc[-1]
            if not (float(retest["high"]) >= fvg_lo and float(retest["high"]) <= local_hi and float(retest["close"]) < float(retest["open"]) and float(retest["close"]) <= fvg_hi):
                continue
            mid = round((fvg_lo + fvg_hi) / 2.0, 2)
            sl, sl_dist, anchor_src = _select_structural_sl("SELL", mid, m15_sweep_extreme, local_hi, atr_now)
            if sl is not None:
                return {"entry": mid, "sl": sl, "sl_dist": sl_dist, "anchor_src": anchor_src, "fvg_zone": f"{fvg_lo:.2f}-{fvg_hi:.2f}", "fvg_width_atr": round((fvg_hi - fvg_lo) / atr_now, 4), "displacement_atr": round(body / c2_atr, 4), "stop_anchor": anchor_src, "retest_time": str(retest.name)}
    return None

def _select_discrete_rr(direction: str, entry: float, risk_dist: float, min_rr: float, liq: dict[str, object]) -> tuple[float, float]:
    # Existing setting is a maximum target-RR tier (2R through configured cap).
    max_tier = max(2, min(int(math.floor(float(min_rr or 2.0) + 1e-9)), 5))
    allowed_tiers = list(range(2, max_tier + 1))
    if direction == "BUY":
        opposing = [lvl for lvl in liq["BSL"] if lvl > entry + 0.05]
        nearest_liq = min(opposing) if opposing else None
        if nearest_liq is None or nearest_liq <= entry + (2.0 * risk_dist):
            return 0.0, 0.0
        chosen = 0
        for tier in allowed_tiers:
            target = entry + tier * risk_dist
            if target <= nearest_liq - 0.05:
                chosen = tier
            else:
                break
        return (float(chosen), round(entry + chosen * risk_dist, 2)) if chosen else (0.0, 0.0)

    opposing = [lvl for lvl in liq["SSL"] if lvl < entry - 0.05]
    nearest_liq = max(opposing) if opposing else None
    if nearest_liq is None or nearest_liq >= entry - (2.0 * risk_dist):
        return 0.0, 0.0
    chosen = 0
    for tier in allowed_tiers:
        target = entry - tier * risk_dist
        if target >= nearest_liq + 0.05:
            chosen = tier
        else:
            break
    return (float(chosen), round(entry - chosen * risk_dist, 2)) if chosen else (0.0, 0.0)

def evaluate_xauusd_setup(m5: pd.DataFrame, m15: pd.DataFrame, h1: pd.DataFrame, h4: pd.DataFrame, min_rr: float = 2.0) -> dict:
    bias, h4_state, h1_state, range_pos = _classify_market_bias(h4, h1)
    liq = _map_liquidity(h4, h1, m15)
    direction, setup_model, sweep_lvl, sweep_ts, trigger_ts, dedup_tag, liq_lvl = _detect_m15_trigger(m15, bias, range_pos, liq)
    if not direction or not setup_model or sweep_lvl is None:
        return {"signal": None, "stage": f"H4 {h4_state} / H1 {h1_state} • Awaiting XAUUSD session sweep/retest", "h4": h4_state, "h1": h1_state}
    # The M5 entry detector starts only after the actual M15 reclaim/BOS confirmation close.
    m5_setup = _detect_m5_entry(m5, direction, sweep_lvl, trigger_ts=trigger_ts)
    if not m5_setup:
        return {"signal": None, "stage": f"{setup_model} ({direction}) • Awaiting post-sweep M5 FVG & $1.80–$5.50 SL", "h4": h4_state, "h1": h1_state}
    entry, stop_loss, sl_distance, anchor_src = m5_setup["entry"], m5_setup["sl"], m5_setup["sl_dist"], m5_setup["anchor_src"]
    rr_tier, take_profit = _select_discrete_rr(direction, entry, sl_distance, min_rr, liq)
    if rr_tier < 2 or take_profit <= 0:
        return {"signal": None, "stage": "Rejected: opposing liquidity does not provide a valid target at the configured RR tier", "h4": h4_state, "h1": h1_state}
    m15_closed = _completed(m15)
    last_closed_ts = str(m15_closed.index[-1]) if not m15_closed.empty else ""
    sess_now = _active_ny_session(m15_closed.index[-1]) if not m15_closed.empty else "UNKNOWN"
    return {
        "signal": {"symbol": "XAUUSD", "strategy_module": "core.xau_usd", "direction": direction, "entry": entry, "invalidation_price": round(sweep_lvl, 2), "sl": stop_loss, "tp": take_profit, "risk_dist": sl_distance, "reward_dist": round(abs(take_profit - entry), 2), "rr": rr_tier, "setup_model": setup_model, "session": sess_now, "liquidity_level": round(liq_lvl, 2), "sweep_time": str(sweep_ts), "trigger_time": str(trigger_ts), "setup_event_id": str(dedup_tag), "sweep_extreme": float(sweep_lvl), "last_closed_candle_time": last_closed_ts, "retest_time": str(m5_setup.get("retest_time", "")), "fvg_evidence": m5_setup.get("fvg_zone", ""), "fvg_width_atr": float(m5_setup.get("fvg_width_atr", 0.0)), "displacement_atr": float(m5_setup.get("displacement_atr", 0.0)), "stop_anchor": str(m5_setup.get("stop_anchor", anchor_src)), "h4_state": h4_state, "h1_state": h1_state, "rationale": f"{setup_model} at {liq_lvl:.2f} confirmed on M5 FVG ({anchor_src})"},
        "stage": f"{setup_model} Ready ({anchor_src} SL ${sl_distance:.2f} | 1:{int(rr_tier)})", "h4": h4_state, "h1": h1_state,
    }
